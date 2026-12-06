"""The Celery app the background scan worker runs, and where its broker lives."""

import re

import pytest
import yaml
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from kombu.transport.redis import Transport

from receipts.scan_store import CLAIM_GRACE_SECONDS
from receipts.tasks import (
    DESTROY_RETRY_COUNTDOWNS,
    PUSH_RETRY_COUNTDOWNS,
    REDIS_RETRY_COUNTDOWN,
    RETRY_COUNTDOWNS,
)
from settledown import celery_app
from settledown.settings import redis_url_with_db


class TestBrokerUrl:
    @pytest.mark.parametrize(
        ("url", "broker"),
        [
            ("redis://localhost:6379/1", "redis://localhost:6379/2"),
            ("redis://localhost:6379", "redis://localhost:6379/2"),
            ("redis://localhost:6379/", "redis://localhost:6379/2"),
            (
                "redis://default:p%40ss@redis.railway.internal:6379",
                "redis://default:p%40ss@redis.railway.internal:6379/2",
            ),
            (
                "rediss://user:secret@[::1]:6380/0?ssl_cert_reqs=required",
                "rediss://user:secret@[::1]:6380/2?ssl_cert_reqs=required",
            ),
            (
                "redis://localhost:6379?db=1&health_check_interval=10",
                "redis://localhost:6379/2?health_check_interval=10",
            ),
        ],
    )
    def test_keeps_the_server_and_options_and_replaces_the_database(self, url, broker):
        assert redis_url_with_db(url, 2) == broker

    def test_a_url_it_cannot_rewrite_asks_for_an_explicit_broker(self):
        with pytest.raises(ImproperlyConfigured, match="CELERY_BROKER_URL"):
            redis_url_with_db("unix:///run/redis.sock?db=1", 2)


class TestWorkerConfiguration:
    def test_reads_django_settings_under_the_celery_namespace(self):
        assert celery_app.conf.broker_url == settings.CELERY_BROKER_URL

    def test_a_scan_survives_a_worker_that_dies(self):
        """A worker that dies leaves its scan's message to be redelivered.

        So does a child the hard limit kills (``task_acks_on_timeout`` is off).
        """
        conf = celery_app.conf
        assert conf.task_acks_late is True
        assert conf.task_reject_on_worker_lost is True
        assert conf.task_acks_on_timeout is False
        assert conf.worker_prefetch_multiplier == 1

    def test_a_lost_broker_connection_leaves_the_running_scans_alone(self):
        """A worker that loses its broker connection lets its scans finish.

        With ``worker_cancel_long_running_tasks_on_connection_loss`` on, every
        broker reconnect killed the scans being read. The message the broker
        then redelivered found the dead child's claim still live, so the photo
        was read again only at the claim's deadline, six minutes later, on a
        second claim and a second model call. Off, the scan finishes on time,
        and the redelivered copy is harmless: it finds the scan held, looks
        again at the deadline and finds it finished.

        The settings leave it at Celery's default, off, which Celery 6.0 turns
        on: this fails on that upgrade, and the setting then has to be set off
        explicitly.
        """
        conf = celery_app.conf

        assert conf.worker_cancel_long_running_tasks_on_connection_loss is False

    def test_a_stopped_worker_gets_time_to_finish_its_scans(self):
        """Compose waits out the hard time limit before it kills a stopped worker.

        Celery answers SIGTERM with a warm shutdown: it takes no more
        messages, waits for the scans being read, each of which ends within
        the hard time limit, then puts back the retries it holds for later.
        That took about 2 seconds after the last scan when measured, so the
        grace period keeps half a minute above the limit.

        Without one, Docker killed the worker seconds into its shutdown, on
        every restart and redeploy. A killed worker's messages come back only
        after the visibility timeout, so each scan it was reading, and each
        retry it held, waited 15 minutes or more.

        The grace period is written in whole seconds (``330s``), the one form
        read here.
        """
        compose = yaml.safe_load(
            (settings.BASE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        )
        grace = re.fullmatch(
            r"(\d+)s", compose["services"]["worker"]["stop_grace_period"]
        )

        assert grace is not None
        assert int(grace[1]) >= celery_app.conf.task_time_limit + 30

    def test_the_visibility_timeout_outlasts_the_hard_limit_and_every_countdown(
        self,
    ):
        """A message is unacknowledged through its countdown and then its run.

        With the Redis transport an ETA retry sits unacknowledged in the worker
        from delivery, so the broker must not put it back before its countdown
        and a whole run have passed, nor while the scan's claim still holds.
        A held claim looks again at most ``hold + 1`` seconds later.

        The soft limit interrupts a scan, so it can retry, before the hard limit
        kills its child. The three values are the ones the plan and the README
        give.
        """
        conf = celery_app.conf
        visibility = conf.broker_transport_options["visibility_timeout"]
        hold = conf.task_time_limit + CLAIM_GRACE_SECONDS
        countdowns = (
            *RETRY_COUNTDOWNS,
            *PUSH_RETRY_COUNTDOWNS,
            *DESTROY_RETRY_COUNTDOWNS,
            REDIS_RETRY_COUNTDOWN,
            hold + 1,
        )

        assert visibility > hold
        assert visibility > max(countdowns) + conf.task_time_limit
        assert conf.task_soft_time_limit < conf.task_time_limit
        assert (conf.task_soft_time_limit, conf.task_time_limit, visibility) == (
            240,
            300,
            900,
        )

    def test_a_push_never_waits_behind_the_queued_scans(self):
        """Pushes have their own queue, which a worker checks first.

        On the one ``celery`` list a push queued after a commit ran only once
        every scan queued before it had been taken. A worker started without
        ``-Q`` (as compose and Railway start it) consumes both, and with the
        priority strategy BRPOP always looks at the push queue first.
        """
        router = celery_app.amqp.router

        assert router.route({}, "receipts.notify_scan")["queue"].name == "push"
        assert router.route({}, "receipts.process_scan")["queue"].name == "celery"
        assert router.route({}, "receipts.destroy_photo")["queue"].name == "celery"
        assert list(celery_app.amqp.queues.consume_from) == ["push", "celery"]
        options = celery_app.conf.broker_transport_options
        assert options["queue_order_strategy"] == "priority"

    def test_a_broker_that_is_down_or_hung_fails_a_publish_within_seconds(self):
        """Without socket timeouts, a publish to a broker that drops packets or
        stops answering held the upload request for minutes, or for good.

        The read timeout stays above the BRPOP timeout, so a worker's idle
        consumer never times out.
        """
        options = celery_app.conf.broker_transport_options

        assert options["socket_connect_timeout"] == 5
        assert options["socket_timeout"] == 5
        assert options["socket_timeout"] > Transport.brpop_timeout

    def test_messages_are_json_only_and_results_are_not_kept(self):
        conf = celery_app.conf
        assert conf.task_serializer == "json"
        assert list(conf.accept_content) == ["json"]
        assert conf.task_ignore_result is True
