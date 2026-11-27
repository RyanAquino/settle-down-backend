"""A real Redis for the tests marked ``redis``.

They exercise what a mock cannot: the scan store's Lua scripts, ``WAITAOF``,
fencing and the pending-bytes cap. They use the Redis at ``REDIS_TEST_URL``
(default ``redis://127.0.0.1:6380/15``, a port the app never uses) and flush
that one database before and after each test, so point it at a throwaway
Redis, e.g.::

    docker run -d --rm --name settledown-test-redis -p 127.0.0.1:6380:6379 \\
        redis:8 redis-server --appendonly yes

When no Redis answers there, the tests skip with the reason; with
``REQUIRE_REDIS=1`` (as in CI) they fail instead.
"""

import asyncio
import os
from collections.abc import Iterator
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
import redis
from django.conf import settings
from django.test import override_settings

from receipts import tasks
from receipts.tasks import notify_scan, process_scan

REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL", "redis://127.0.0.1:6380/15")
REQUIRE_REDIS = os.environ.get("REQUIRE_REDIS") == "1"


def _database(url: str) -> tuple[str, int, int]:
    parts = urlsplit(url)
    return (parts.hostname or "", parts.port or 6379, int(parts.path[1:] or 0))


def _unusable(reason: str) -> None:
    if REQUIRE_REDIS:
        pytest.fail(f"REQUIRE_REDIS=1, but {reason}")
    pytest.skip(f"{reason}; set REDIS_TEST_URL, or REQUIRE_REDIS=1 to fail instead")


@pytest.fixture(autouse=True)
def _no_real_broker() -> Iterator[None]:
    """Fail a test that would publish a real Celery message.

    The broker is the developer's own Redis. A test that queues a task
    patches ``receipts.scan_jobs._publish`` or the task's ``delay``, which
    takes precedence.
    """
    reached = AssertionError("a test reached the real Celery broker")
    with (
        patch.object(process_scan, "apply_async", side_effect=reached),
        patch.object(notify_scan, "apply_async", side_effect=reached),
    ):
        yield


@pytest.fixture
def redis_db(request: pytest.FixtureRequest) -> Iterator[redis.Redis]:
    """An empty test database, also used as the cache the scan store runs on."""
    if request.node.get_closest_marker("redis") is None:
        pytest.fail("A test using a real Redis must be marked redis")
    # Never flush a database the app itself uses.
    test_db = _database(REDIS_TEST_URL)
    if test_db[2] == 0 or test_db in {
        _database(settings.REDIS_URL),
        _database(settings.CELERY_BROKER_URL),
    }:
        pytest.fail(f"REDIS_TEST_URL {REDIS_TEST_URL} is a database the app uses")
    client = redis.Redis.from_url(REDIS_TEST_URL)
    try:
        client.ping()
    except redis.RedisError as error:
        client.close()
        _unusable(f"no Redis answers at {REDIS_TEST_URL} ({error})")
    client.flushdb()
    caches = {
        "default": {
            **settings.CACHES["default"],
            "LOCATION": REDIS_TEST_URL,
        }
    }
    try:
        with override_settings(CACHES=caches):
            yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture
def aof_redis(redis_db: redis.Redis) -> redis.Redis:
    """The test database, on a Redis that writes an append-only file."""
    if redis_db.config_get("appendonly").get("appendonly") != "yes":
        _unusable(f"the Redis at {REDIS_TEST_URL} runs without appendonly yes")
    return redis_db


@pytest.fixture
def worker_loop() -> Iterator[tasks._WorkerLoop]:
    """A fresh per-process loop for each test, closed afterwards."""
    loops: list[asyncio.AbstractEventLoop] = []
    new_event_loop = asyncio.new_event_loop

    def tracked() -> asyncio.AbstractEventLoop:
        loops.append(new_event_loop())
        return loops[-1]

    with (
        patch.object(tasks, "worker_loop", tasks._WorkerLoop()) as fresh,
        patch("receipts.tasks.asyncio.new_event_loop", side_effect=tracked),
    ):
        yield fresh
    for loop in loops:
        loop.close()
