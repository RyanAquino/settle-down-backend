"""The background scan tasks, with the scan store and the outbound calls mocked.

``process_scan``, ``notify_scan`` and ``destroy_photo`` run in this process
through ``.run``, with the Celery request (task ID, retries) pushed by hand
and ``retry`` patched, so no broker is involved. The scan store's own
behaviour is tested against a real Redis in ``test_scan_store.py``.
"""

import asyncio
import json
import logging
import os
import signal
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
import redis
import requests
from billiard.exceptions import SoftTimeLimitExceeded
from celery import Task
from celery.exceptions import OperationalError, Retry
from cloudinary.exceptions import Error as CloudinaryError
from cloudinary.exceptions import GeneralError, RateLimited
from pydantic_ai import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.exceptions import ContentFilterError

from receipts import tasks
from receipts.allocation import TranscriptionError
from receipts.expo_push import PushTemporaryError
from receipts.image_hosting import PhotoGoneError, download_receipt_image
from receipts.scan_store import (
    AlreadyFinished,
    Claim,
    ContendedError,
    FinishedScan,
    Held,
    PushHeld,
    WritesRefusedError,
)
from receipts.schemas import OCRReceiptPostOut
from receipts.tasks import (
    DESTROY_RETRY_COUNTDOWNS,
    MAX_CLAIMS,
    PUSH_RETRY_COUNTDOWNS,
    classify,
    destroy_later,
    destroy_photo,
    notify_scan,
    process_scan,
)

pytestmark = pytest.mark.usefixtures("worker_loop")

STORE_UNAVAILABLE = [
    redis.ConnectionError("reset"),
    redis.TimeoutError("slow"),
    WritesRefusedError("MISCONF Redis is configured to save RDB snapshots"),
    ContendedError("Another client changed the key on each of 5 tries"),
]
"""What a scan store call raises when Redis cannot serve it for now: it cannot
be reached, it is too slow, it refuses writes, or other clients kept changing
the key between the call's read and its write."""

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42+09:00"
PHOTO_URL = "https://res.cloudinary.com/demo/image/upload/v1/abc.jpg"
PHOTO_ID = "abc"


def _receipt(reconciliation: str = "reconciled") -> OCRReceiptPostOut:
    return OCRReceiptPostOut.model_validate(
        {
            "receipt_items": [
                {
                    "english_name": "Onigiri",
                    "japanese_name": "おにぎり",
                    "item_order": 1,
                    "cost": 300.0 if reconciliation == "reconciled" else 0.0,
                    "quantity": 2,
                    "discount": 0.0,
                    "list_price": 300.0,
                }
            ],
            "en_shop_name": "Sample Mart",
            "jp_shop_name": "サンプルマート",
            "tax_percentage": 10.0,
            "total_amount": 330.0,
            "receipt_date": "2026-05-30T12:34:56",
            "receipt_image_url": PHOTO_URL,
            "decimal_places": 0,
            "adjustments": [],
            "tax_lines": [],
            "reconciliation": {"status": reconciliation, "difference": 0.0},
        }
    )


def _claim(attempts: int = 1, photo_id: str | None = PHOTO_ID) -> Claim:
    return Claim(
        fence="fence-1",
        attempts=attempts,
        photo_url=PHOTO_URL,
        photo_id=photo_id,
        captured_at=CAPTURED_AT,
    )


@contextmanager
def _request(task, **request):
    task.push_request(**request)
    try:
        yield
    finally:
        task.pop_request()


@pytest.fixture
def store():
    """The scan store as the tasks see it: claims succeed, commits win."""
    with patch("receipts.tasks.scan_store") as store:
        store.claim.return_value = _claim()
        store.commit.return_value = True
        store.release.return_value = True
        yield store


@pytest.fixture
def download():
    """The photo the upload hosted, as the worker downloads it."""
    with patch(
        "receipts.tasks.download_receipt_image", return_value=b"jpeg-bytes"
    ) as download:
        yield download


@pytest.fixture
def pipeline(download):
    with patch("receipts.tasks.scan_hosted_receipt", new=AsyncMock()) as scan:
        scan.return_value = _receipt()
        yield scan


@pytest.fixture
def notify():
    with patch.object(notify_scan, "delay") as delay:
        yield delay


@pytest.fixture
def destroy():
    with patch("receipts.tasks.destroy_later") as destroy_later:
        yield destroy_later


def _process(task_id: str | None = "task-1") -> None:
    with _request(process_scan, id=task_id):
        process_scan.run(OWNER, SCAN_ID)


class TestClassify:
    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            (ModelHTTPError(429, "model"), "temporary"),
            (ModelHTTPError(408, "model"), "temporary"),
            (ModelHTTPError(500, "model"), "temporary"),
            (ModelHTTPError(503, "model"), "temporary"),
            (ModelHTTPError(401, "model"), "failed"),
            (ModelHTTPError(402, "model"), "failed"),
            (ModelHTTPError(400, "model"), "failed"),
            (ModelAPIError("model", "Connection error."), "temporary"),
            (SoftTimeLimitExceeded(), "temporary"),
            (requests.ConnectionError("photo host down"), "temporary"),
            (requests.Timeout("photo host slow"), "temporary"),
            (requests.HTTPError("503"), "temporary"),
            (TimeoutError(), "temporary"),
            (PhotoGoneError("The photo host answered 404"), "failed"),
            (
                UnexpectedModelBehavior("Exceeded maximum output retries (2)"),
                "unreadable",
            ),
            (ContentFilterError("filtered"), "unreadable"),
            (TranscriptionError("no items"), "unreadable"),
            (ValueError("a bug"), "failed"),
            (KeyError("a bug"), "failed"),
        ],
    )
    def test_says_whether_a_retry_may_help(self, error, outcome):
        assert classify(error) == outcome


@pytest.mark.usefixtures("destroy")
class TestProcessScan:
    def test_a_reconciled_receipt_is_ready_and_its_push_is_queued(
        self, store, download, pipeline, notify, destroy
    ):
        """The photo is downloaded from where the upload hosted it, and kept:
        it is the receipt's image. An undated receipt is dated when the photo
        was taken, not when it was read."""
        _process()

        store.claim.assert_called_once_with(
            OWNER,
            SCAN_ID,
            task_id="task-1",
            fence=store.claim.call_args.kwargs["fence"],
        )
        fence = store.claim.call_args.kwargs["fence"]
        assert len(fence) == 32
        download.assert_called_once_with(PHOTO_URL)
        pipeline.assert_awaited_once_with(
            b"jpeg-bytes", PHOTO_URL, datetime.fromisoformat(CAPTURED_AT)
        )
        store.commit.assert_called_once_with(
            OWNER,
            SCAN_ID,
            fence=fence,
            status="ready",
            receipt_json=_receipt().model_dump_json(),
        )
        notify.assert_called_once_with(OWNER, SCAN_ID)
        destroy.assert_not_called()

    @pytest.mark.parametrize("reconciliation", ["needs_review", "mismatch"])
    def test_a_receipt_that_does_not_reconcile_needs_review(
        self, store, pipeline, notify, destroy, reconciliation
    ):
        """A person reviews it in the app, with its photo."""
        pipeline.return_value = _receipt(reconciliation)

        _process()

        assert store.commit.call_args.kwargs["status"] == "needs_review"
        receipt = json.loads(store.commit.call_args.kwargs["receipt_json"])
        assert receipt["reconciliation"]["status"] == reconciliation
        destroy.assert_not_called()

    def test_each_claim_gets_its_own_fence(self, store, pipeline, notify):
        _process()
        _process()

        first, second = (call.kwargs["fence"] for call in store.claim.call_args_list)
        assert first != second

    def test_a_run_without_a_task_id_never_takes_over_another_claim(
        self, store, pipeline, notify
    ):
        _process(task_id=None)
        _process(task_id=None)

        first, second = (call.kwargs["task_id"] for call in store.claim.call_args_list)
        assert len(first) == len(second) == 32
        assert first != second

    def test_a_scan_this_task_still_holds_is_looked_at_again_at_its_deadline(
        self, store, pipeline, notify
    ):
        """A redelivered copy of a message whose first delivery still runs, or
        died: it never reads the scan while that claim lasts."""
        store.claim.return_value = Held(seconds_left=42)

        with (
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            _process()

        retry.assert_called_once_with(countdown=43)
        pipeline.assert_not_awaited()
        store.commit.assert_not_called()
        store.release.assert_not_called()

    def test_a_scan_that_is_not_waiting_is_left_alone(self, store, pipeline, notify):
        store.claim.return_value = None

        _process()

        pipeline.assert_not_awaited()
        store.commit.assert_not_called()
        notify.assert_not_called()

    @pytest.mark.parametrize(
        ("finished", "destroyed"),
        [
            (AlreadyFinished("unreadable", PHOTO_ID), [PHOTO_ID]),
            (AlreadyFinished("failed", PHOTO_ID), [PHOTO_ID]),
            (AlreadyFinished("failed", None), []),
            (AlreadyFinished("ready", None), []),
            (AlreadyFinished("needs_review", None), []),
        ],
    )
    def test_a_scan_an_earlier_run_finished_gets_what_its_end_queues(
        self, store, download, pipeline, notify, destroy, finished, destroyed
    ):
        """That run may have ended right after its commit (every reply lost, or
        the soft time limit), before it queued the push and the destroy. The
        push is claimed before it is sent and a photo already destroyed is
        "not found", so queuing them again is harmless."""
        store.claim.return_value = finished

        _process()

        download.assert_not_called()
        pipeline.assert_not_awaited()
        store.commit.assert_not_called()
        notify.assert_called_once_with(OWNER, SCAN_ID)
        assert [c.args[0] for c in destroy.call_args_list] == destroyed

    def test_a_scan_claimed_too_often_fails_without_another_read(
        self, store, download, pipeline, notify, destroy, caplog
    ):
        store.claim.return_value = _claim(attempts=MAX_CLAIMS + 1)

        with caplog.at_level(logging.ERROR, logger="receipts.tasks"):
            _process()

        download.assert_not_called()
        pipeline.assert_not_awaited()
        assert store.commit.call_args.kwargs["status"] == "failed"
        assert store.commit.call_args.kwargs["receipt_json"] is None
        assert "claimed 4 times" in caplog.text
        notify.assert_called_once_with(OWNER, SCAN_ID)
        destroy.assert_called_once_with(PHOTO_ID)

    @pytest.mark.parametrize(
        "error",
        [
            requests.ConnectionError("photo host down"),
            requests.Timeout("photo host slow"),
            requests.HTTPError("503 Server Error"),
        ],
    )
    def test_a_download_that_may_pass_is_retried(
        self, store, download, pipeline, notify, destroy, error
    ):
        download.side_effect = error

        with (
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            _process()

        pipeline.assert_not_awaited()
        store.release.assert_called_once()
        retry.assert_called_once_with(countdown=15, exc=error)
        store.commit.assert_not_called()
        destroy.assert_not_called()

    @pytest.mark.parametrize("status_code", [408, 429])
    def test_a_download_the_host_asks_to_try_later_is_retried(
        self, store, download, pipeline, notify, destroy, status_code
    ):
        """A timeout or a rate limit on the CDN: the photo is still there, so
        the scan is read again later and its photo kept."""
        download.side_effect = download_receipt_image
        answer = requests.Response()
        answer.status_code = status_code
        answer.url = PHOTO_URL

        with (
            patch("receipts.image_hosting.requests.get", return_value=answer),
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            _process()

        pipeline.assert_not_awaited()
        store.release.assert_called_once()
        assert retry.call_args.kwargs["countdown"] == 15
        assert isinstance(retry.call_args.kwargs["exc"], requests.HTTPError)
        store.commit.assert_not_called()
        notify.assert_not_called()
        destroy.assert_not_called()

    def test_a_photo_gone_from_its_host_fails_the_scan(
        self, store, download, pipeline, notify, destroy, caplog
    ):
        error = PhotoGoneError("The photo host answered 404")
        download.side_effect = error

        with (
            patch.object(process_scan, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _process()

        retry.assert_not_called()
        pipeline.assert_not_awaited()
        assert store.commit.call_args.kwargs["status"] == "failed"
        (record,) = caplog.records
        assert record.exc_info[1] is error
        notify.assert_called_once_with(OWNER, SCAN_ID)
        destroy.assert_called_once_with(PHOTO_ID)

    @pytest.mark.parametrize(("attempts", "countdown"), [(1, 15), (2, 60)])
    def test_a_temporary_failure_is_retried_with_backoff(
        self, store, pipeline, notify, attempts, countdown, caplog
    ):
        store.claim.return_value = _claim(attempts=attempts)
        error = ModelHTTPError(503, "model")
        pipeline.side_effect = error

        with (
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            caplog.at_level(logging.WARNING, logger="receipts.tasks"),
            pytest.raises(Retry),
        ):
            _process()

        store.release.assert_called_once_with(
            OWNER, SCAN_ID, fence=store.claim.call_args.kwargs["fence"]
        )
        retry.assert_called_once_with(countdown=countdown, exc=error)
        store.commit.assert_not_called()
        (record,) = caplog.records
        assert record.exc_info[1] is error

    def test_a_temporary_failure_on_the_last_claim_fails(
        self, store, pipeline, notify, destroy, caplog
    ):
        store.claim.return_value = _claim(attempts=MAX_CLAIMS)
        pipeline.side_effect = requests.ConnectionError("photo host down")

        with (
            patch.object(process_scan, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _process()

        retry.assert_not_called()
        store.release.assert_not_called()
        assert store.commit.call_args.kwargs["status"] == "failed"
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Scan {SCAN_ID} failed: a temporary problem outlasted claim 3"
        )
        assert isinstance(record.exc_info[1], requests.ConnectionError)
        notify.assert_called_once()
        destroy.assert_called_once_with(PHOTO_ID)

    def test_a_retry_whose_claim_was_lost_stops(self, store, pipeline, notify):
        store.release.return_value = False
        pipeline.side_effect = ModelAPIError("model", "Connection error.")

        with patch.object(process_scan, "retry") as retry:
            _process()

        retry.assert_not_called()
        store.commit.assert_not_called()
        notify.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (
                UnexpectedModelBehavior(
                    "Exceeded maximum retries", body='{"choices": []}'
                ),
                "UnexpectedModelBehavior('Exceeded maximum retries')",
            ),
            (TranscriptionError("no items"), "TranscriptionError('no items')"),
        ],
    )
    def test_a_photo_the_model_cannot_read_is_unreadable(
        self, store, pipeline, notify, destroy, caplog, error, reason
    ):
        """A blurred photo, or not a receipt: the phone asks for another photo.

        That is an outcome, not a fault, so it is one warning line with the
        reason, without the traceback or the model's whole response.
        """
        pipeline.side_effect = error

        with caplog.at_level(logging.INFO, logger="receipts.tasks"):
            _process()

        assert store.commit.call_args.kwargs["status"] == "unreadable"
        assert store.commit.call_args.kwargs["receipt_json"] is None
        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"Scan {SCAN_ID} is unreadable (claim 1): {reason}"
        )
        assert record.exc_info is None
        notify.assert_called_once()
        destroy.assert_called_once_with(PHOTO_ID)

    @pytest.mark.parametrize("error", [TranscriptionError("no items"), ValueError()])
    def test_a_scan_an_earlier_redis_stored_keeps_its_photo(
        self, store, pipeline, notify, destroy, error
    ):
        """Redis restarted since: its snapshot may have rolled back a scan whose
        receipt the phone already filed with this photo, so the claim names no
        photo to destroy. The scan still ends, with its push."""
        store.claim.return_value = _claim(photo_id=None)
        pipeline.side_effect = error

        _process()

        store.commit.assert_called_once()
        notify.assert_called_once_with(OWNER, SCAN_ID)
        destroy.assert_not_called()

    def test_an_unexpected_error_fails_at_once(
        self, store, pipeline, notify, destroy, caplog
    ):
        pipeline.side_effect = ValueError("a bug")

        with (
            patch.object(process_scan, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _process()

        retry.assert_not_called()
        assert store.commit.call_args.kwargs["status"] == "failed"
        (record,) = caplog.records
        assert record.getMessage() == f"Scan {SCAN_ID} failed (claim 1)"
        assert isinstance(record.exc_info[1], ValueError)
        destroy.assert_called_once_with(PHOTO_ID)

    @pytest.mark.parametrize("error", [None, ValueError("a bug")])
    def test_an_outcome_the_claim_lost_is_dropped(
        self, store, pipeline, notify, destroy, error
    ):
        """Deleted while being read, or taken over: no outcome and no push.

        Nor is the photo destroyed: the delete destroys it, or the claim that
        took over still has to read it.
        """
        pipeline.side_effect = error
        store.commit.return_value = False

        _process()

        store.commit.assert_called_once()
        notify.assert_not_called()
        destroy.assert_not_called()

    @pytest.mark.parametrize("error", STORE_UNAVAILABLE)
    @pytest.mark.parametrize("step", ["claim", "release", "commit"])
    def test_a_redis_call_that_fails_retries_the_message_instead_of_ending_it(
        self, store, pipeline, notify, step, error, caplog
    ):
        """Celery acknowledges a task that raised, which would strand the scan.
        The outcome is kept while the commit is tried again in this run. A
        Redis that refuses writes for now (a snapshot it could not save, a
        replica after a failover) is as temporary as one that is unreachable."""
        if step == "release":
            pipeline.side_effect = ModelHTTPError(503, "model")
        getattr(store, step).side_effect = error

        with (
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            patch("receipts.tasks.time.sleep") as sleep,
            caplog.at_level(logging.WARNING, logger="receipts.tasks"),
            pytest.raises(Retry),
        ):
            _process()

        retry.assert_called_once_with(countdown=tasks.REDIS_RETRY_COUNTDOWN, exc=error)
        notify.assert_not_called()
        assert caplog.records[-1].getMessage() == (
            f"Scan {SCAN_ID} was interrupted outside the read; trying again in 30 s"
        )
        if step == "commit":
            assert store.commit.call_count == len(tasks.STORE_RETRY_PAUSES) + 1
            assert [c.args for c in sleep.call_args_list] == [
                (pause,) for pause in tasks.STORE_RETRY_PAUSES
            ]
            pipeline.assert_awaited_once()

    @pytest.mark.parametrize("error", STORE_UNAVAILABLE)
    def test_a_commit_that_fails_once_is_tried_again_with_the_same_fence(
        self, store, pipeline, notify, error
    ):
        store.commit.side_effect = [error, True]

        with patch("receipts.tasks.time.sleep") as sleep:
            _process()

        first, second = store.commit.call_args_list
        assert first == second
        sleep.assert_called_once_with(tasks.STORE_RETRY_PAUSES[0])
        notify.assert_called_once_with(OWNER, SCAN_ID)

    def test_the_soft_time_limit_outside_the_read_retries_the_message(
        self, store, pipeline, notify
    ):
        error = SoftTimeLimitExceeded()
        store.commit.side_effect = error

        with (
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            _process()

        retry.assert_called_once_with(countdown=tasks.REDIS_RETRY_COUNTDOWN, exc=error)
        store.commit.assert_called_once()

    @pytest.mark.parametrize("step", ["claim", "commit"])
    def test_a_redis_error_that_is_not_transient_ends_the_task(
        self, store, pipeline, notify, step
    ):
        """Redis answered that the call itself is at fault, which no retry gets
        past: a scan store bug must not loop for good."""
        getattr(store, step).side_effect = redis.ResponseError("WRONGTYPE")

        with (
            patch.object(process_scan, "retry") as retry,
            patch("receipts.tasks.time.sleep") as sleep,
            pytest.raises(redis.ResponseError),
        ):
            _process()

        retry.assert_not_called()
        sleep.assert_not_called()
        getattr(store, step).assert_called_once()

    def test_a_push_that_cannot_be_queued_is_logged(
        self, store, pipeline, notify, caplog
    ):
        notify.side_effect = OperationalError("broker down")

        with caplog.at_level(logging.ERROR, logger="receipts.tasks"):
            _process()

        store.commit.assert_called_once()
        (record,) = caplog.records
        assert "Could not queue the push" in record.getMessage()

    def test_a_destroy_that_cannot_be_queued_is_logged_after_the_push(
        self, store, pipeline, notify, caplog
    ):
        """The real ``destroy_later``: the scan still ends, with its push."""
        pipeline.side_effect = TranscriptionError("no items")

        with (
            patch("receipts.tasks.destroy_later", wraps=destroy_later),
            patch.object(
                destroy_photo, "apply_async", side_effect=OperationalError("down")
            ),
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _process()

        notify.assert_called_once_with(OWNER, SCAN_ID)
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Could not queue the destruction of photo {PHOTO_ID}"
        )


def _finished(status="ready", receipt=None) -> FinishedScan:
    return FinishedScan(
        status=status,
        captured_at=CAPTURED_AT,
        receipt_json=None if receipt is None else receipt.model_dump_json(),
    )


@pytest.fixture
def push():
    with patch("receipts.tasks.send_push", return_value="sent") as send_push:
        yield send_push


def _notify(retries: int = 0) -> None:
    with _request(notify_scan, id="task-2", retries=retries):
        notify_scan.run(OWNER, SCAN_ID)


TOKEN = "ExponentPushToken[abc]"


@pytest.fixture
def notified(store):
    """The scan store for a push: the owner has a token, and the push is free."""
    store.push_token.return_value = TOKEN
    store.claim_push.return_value = _finished()
    return store


def _push_fence(store):
    return store.claim_push.call_args.kwargs["fence"]


class TestNotifyScan:
    def test_a_ready_scan_names_its_merchant(self, notified, push):
        """The push is claimed under a fence of the run's own, and recorded once
        Expo took it, so no later message sends it again."""
        notified.claim_push.return_value = _finished(receipt=_receipt())

        _notify()

        notified.push_token.assert_called_once_with(OWNER)
        notified.claim_push.assert_called_once_with(
            OWNER, SCAN_ID, fence=_push_fence(notified)
        )
        assert len(_push_fence(notified)) == 32
        token, message = push.call_args.args
        assert token == TOKEN
        assert message.title == "Receipt ready"
        assert message.body == "Your Sample Mart receipt is ready to split."
        assert message.data == {
            "type": "scan-result",
            "scanId": SCAN_ID,
            "status": "ready",
        }
        notified.commit_push.assert_called_once_with(OWNER, SCAN_ID)
        notified.forget_push_token.assert_not_called()
        notified.release_push.assert_not_called()

    def test_each_run_claims_under_its_own_fence(self, notified, push):
        """A copy of the message is another run, so it never passes for the
        one that holds the push."""
        _notify()
        _notify()

        first, second = (c.kwargs["fence"] for c in notified.claim_push.call_args_list)
        assert first != second

    def test_an_unreadable_scan_names_the_capture_time(self, notified, push):
        notified.claim_push.return_value = _finished("unreadable")

        _notify()

        _, message = push.call_args.args
        assert message.body == (
            "Your receipt from 19:05 needs another photo. Tap to retake it."
        )

    def test_the_push_shows_the_time_as_the_phone_does(self, notified, push):
        notified.claim_push.return_value = FinishedScan(
            status="failed",
            captured_at=CAPTURED_AT,
            receipt_json=None,
            captured_label="7:05 PM",
        )

        _notify()

        _, message = push.call_args.args
        assert (
            message.body
            == "Your receipt from 7:05 PM is still saved. Tap to try again."
        )

    def test_a_scan_that_is_gone_unfinished_or_already_pushed_gets_no_push(
        self, notified, push
    ):
        """The phone picked it up (deleted), it expired, or another message
        sent its push already."""
        notified.claim_push.return_value = None

        with patch.object(notify_scan, "retry") as retry:
            _notify()

        push.assert_not_called()
        retry.assert_not_called()
        notified.commit_push.assert_not_called()

    def test_a_push_another_run_holds_is_looked_at_again_at_its_deadline(
        self, notified, push, caplog
    ):
        """A copy of the message the broker put back while the first delivery
        still sends, or a claim nobody ended (its run died, lost the reply or
        could not give it back): this message sends nothing now, and looks
        again once that claim has ended."""
        notified.claim_push.return_value = PushHeld(seconds_left=42)

        with (
            patch.object(notify_scan, "retry", side_effect=Retry()) as retry,
            caplog.at_level(logging.INFO, logger="receipts.tasks"),
            pytest.raises(Retry),
        ):
            _notify()

        retry.assert_called_once_with(countdown=43)
        push.assert_not_called()
        notified.commit_push.assert_not_called()
        notified.release_push.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == (
            f"The push for scan {SCAN_ID} is held by another run; "
            "looking again in 43 s"
        )

    def test_a_held_push_is_given_up_once_the_retries_are_spent(
        self, notified, push, caplog
    ):
        notified.claim_push.return_value = PushHeld(seconds_left=42)

        with (
            patch.object(notify_scan, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _notify(retries=len(PUSH_RETRY_COUNTDOWNS))

        retry.assert_not_called()
        push.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Gave up on the push for scan {SCAN_ID}, which another run still holds"
        )

    def test_an_owner_without_a_token_gets_no_push(self, store, push):
        store.push_token.return_value = None

        _notify()

        store.claim_push.assert_not_called()
        push.assert_not_called()

    def test_a_token_expo_no_longer_knows_is_forgotten(self, notified, push):
        """Expo answered for good, so the push is over all the same."""
        push.return_value = "device_not_registered"

        _notify()

        notified.commit_push.assert_called_once_with(OWNER, SCAN_ID)
        notified.forget_push_token.assert_called_once_with(OWNER, TOKEN)

    def test_a_rejected_push_is_not_retried(self, notified, push):
        push.return_value = "rejected"

        with patch.object(notify_scan, "retry") as retry:
            _notify()

        retry.assert_not_called()
        notified.commit_push.assert_called_once_with(OWNER, SCAN_ID)
        notified.forget_push_token.assert_not_called()
        notified.release_push.assert_not_called()

    @pytest.mark.parametrize(("retries", "countdown"), [(0, 30), (1, 120), (2, 300)])
    def test_a_temporary_failure_is_retried_within_the_visibility_timeout(
        self, notified, push, retries, countdown, settings
    ):
        """The push is given back first, under the fence that claimed it, so
        the retry can claim it at once."""
        error = PushTemporaryError("503")
        push.side_effect = error

        with (
            patch.object(notify_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            _notify(retries=retries)

        notified.release_push.assert_called_once_with(
            OWNER, SCAN_ID, fence=_push_fence(notified)
        )
        notified.commit_push.assert_not_called()
        retry.assert_called_once_with(countdown=countdown, exc=error)
        visibility = settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"]
        assert countdown < visibility

    @pytest.mark.parametrize("error", STORE_UNAVAILABLE)
    @pytest.mark.parametrize("step", ["push_token", "claim_push"])
    def test_a_redis_call_that_fails_is_retried_like_a_temporary_failure(
        self, notified, push, step, error
    ):
        """The claim is first tried again within the run, under the same fence."""
        getattr(notified, step).side_effect = error

        with (
            patch.object(notify_scan, "retry", side_effect=Retry()) as retry,
            patch("receipts.tasks.time.sleep") as sleep,
            pytest.raises(Retry),
        ):
            _notify(retries=1)

        retry.assert_called_once_with(countdown=120, exc=error)
        push.assert_not_called()
        if step == "claim_push":
            first, *others = notified.claim_push.call_args_list
            assert others == [first] * len(tasks.STORE_RETRY_PAUSES)
            assert [c.args for c in sleep.call_args_list] == [
                (pause,) for pause in tasks.STORE_RETRY_PAUSES
            ]

    def test_a_redis_error_that_is_not_transient_ends_the_task(self, notified, push):
        """A fault in the call itself, which a retry would only repeat."""
        notified.claim_push.side_effect = redis.ResponseError("WRONGTYPE")

        with (
            patch.object(notify_scan, "retry") as retry,
            patch("receipts.tasks.time.sleep") as sleep,
            pytest.raises(redis.ResponseError),
        ):
            _notify()

        retry.assert_not_called()
        sleep.assert_not_called()
        notified.claim_push.assert_called_once()
        push.assert_not_called()

    def test_a_push_claim_whose_reply_was_lost_is_asked_for_again(
        self, notified, push, caplog
    ):
        """Redis applied the claim and the reply never came: the run asks again
        under the same fence, is handed the scan, and sends the push, where a
        new fence would find the push held."""
        notified.claim_push.side_effect = [redis.TimeoutError("slow"), _finished()]

        with (
            patch.object(notify_scan, "retry") as retry,
            patch("receipts.tasks.time.sleep") as sleep,
            caplog.at_level(logging.WARNING, logger="receipts.tasks"),
        ):
            _notify()

        first, second = notified.claim_push.call_args_list
        assert first == second
        sleep.assert_called_once_with(tasks.STORE_RETRY_PAUSES[0])
        push.assert_called_once()
        notified.commit_push.assert_called_once_with(OWNER, SCAN_ID)
        retry.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Could not claim the push of scan {SCAN_ID}; trying again in 0.5 s"
        )

    @pytest.mark.parametrize("error", STORE_UNAVAILABLE)
    def test_a_push_that_cannot_be_given_back_is_still_retried(
        self, notified, push, error
    ):
        """Expo could not take the push and Redis cannot be reached to give it
        back, however often the run tries: the message is retried all the
        same, and its retry finds the push held until the claim ends."""
        push.side_effect = PushTemporaryError("503")
        notified.release_push.side_effect = error

        with (
            patch.object(notify_scan, "retry", side_effect=Retry()) as retry,
            patch("receipts.tasks.time.sleep"),
            pytest.raises(Retry),
        ):
            _notify()

        assert notified.release_push.call_count == len(tasks.STORE_RETRY_PAUSES) + 1
        retry.assert_called_once_with(countdown=30, exc=error)

    def test_a_push_given_back_on_a_later_try_is_retried_for_expo(self, notified, push):
        error = PushTemporaryError("503")
        push.side_effect = error
        notified.release_push.side_effect = [redis.TimeoutError("slow"), None]

        with (
            patch.object(notify_scan, "retry", side_effect=Retry()) as retry,
            patch("receipts.tasks.time.sleep"),
            pytest.raises(Retry),
        ):
            _notify()

        first, second = notified.release_push.call_args_list
        assert first == second
        retry.assert_called_once_with(countdown=30, exc=error)

    @pytest.mark.parametrize("error", STORE_UNAVAILABLE)
    @pytest.mark.parametrize("delivery", ["sent", "device_not_registered"])
    def test_a_push_that_was_sent_but_not_recorded_is_not_sent_again(
        self, notified, push, delivery, error, caplog
    ):
        """Redis cannot be reached to record it: failing the run would have its
        retry send the push a second time for certain, so the run ends, and
        what a ticket still asks for (forgetting a dead token) is done."""
        push.return_value = delivery
        notified.commit_push.side_effect = error

        with (
            patch.object(notify_scan, "retry") as retry,
            patch("receipts.tasks.time.sleep"),
            caplog.at_level(logging.WARNING, logger="receipts.tasks"),
        ):
            _notify()

        retry.assert_not_called()
        push.assert_called_once()
        assert notified.commit_push.call_count == len(tasks.STORE_RETRY_PAUSES) + 1
        assert caplog.records[-1].getMessage() == (
            f"The push for scan {SCAN_ID} was sent but could not be recorded; "
            "another message for the scan may send it again"
        )
        assert notified.forget_push_token.called is (delivery != "sent")

    def test_celerys_own_retry_cap_lets_every_countdown_run(self):
        """The task stops retrying itself after its countdowns, and Celery's
        default cap must not stop it sooner."""
        assert notify_scan.max_retries == Task.max_retries
        assert Task.max_retries is not None
        assert len(PUSH_RETRY_COUNTDOWNS) <= Task.max_retries

    def test_gives_up_after_three_retries(self, notified, push, caplog):
        push.side_effect = PushTemporaryError("503")

        with (
            patch.object(notify_scan, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _notify(retries=3)

        retry.assert_not_called()
        (record,) = caplog.records
        assert "Gave up sending the push" in record.getMessage()
        assert isinstance(record.exc_info[1], PushTemporaryError)


def _destroy(retries: int = 0) -> None:
    with _request(destroy_photo, id="task-3", retries=retries):
        destroy_photo.run(PHOTO_ID)


@pytest.fixture
def cloudinary_destroy():
    with patch("receipts.tasks.cloudinary_destroy_file") as destroy_file:
        yield destroy_file


class TestDestroyPhoto:
    def test_destroys_the_photo(self, cloudinary_destroy):
        _destroy()

        cloudinary_destroy.assert_called_once_with(PHOTO_ID)

    @pytest.mark.parametrize(("retries", "countdown"), [(0, 30), (1, 120), (2, 300)])
    @pytest.mark.parametrize(
        "error",
        [
            CloudinaryError("Socket error: timed out"),
            GeneralError("down"),
            RateLimited("slow down"),
        ],
    )
    def test_a_failure_is_retried_within_the_visibility_timeout(
        self, cloudinary_destroy, retries, countdown, error, settings, caplog
    ):
        cloudinary_destroy.side_effect = error

        with (
            patch.object(destroy_photo, "retry", side_effect=Retry()) as retry,
            caplog.at_level(logging.WARNING, logger="receipts.tasks"),
            pytest.raises(Retry),
        ):
            _destroy(retries=retries)

        retry.assert_called_once_with(countdown=countdown, exc=error)
        visibility = settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"]
        assert countdown < visibility
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Could not destroy photo {PHOTO_ID} yet; trying again"
        )

    def test_celerys_own_retry_cap_lets_every_countdown_run(self):
        """The task stops retrying itself after its countdowns, and Celery's
        default cap must not stop it sooner."""
        assert destroy_photo.max_retries == Task.max_retries
        assert Task.max_retries is not None
        assert len(DESTROY_RETRY_COUNTDOWNS) <= Task.max_retries

    def test_gives_up_after_three_retries_and_logs(self, cloudinary_destroy, caplog):
        cloudinary_destroy.side_effect = GeneralError("down")

        with (
            patch.object(destroy_photo, "retry") as retry,
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            _destroy(retries=len(DESTROY_RETRY_COUNTDOWNS))

        retry.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == f"Gave up destroying photo {PHOTO_ID}"
        assert isinstance(record.exc_info[1], GeneralError)


class TestDestroyLater:
    def test_queues_the_destroy_task_by_its_public_id(self):
        with patch.object(destroy_photo, "delay") as delay:
            destroy_later(PHOTO_ID)

        delay.assert_called_once_with(PHOTO_ID)

    def test_a_publish_that_fails_is_only_logged(self, caplog):
        with (
            patch.object(destroy_photo, "delay", side_effect=OperationalError("down")),
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            destroy_later(PHOTO_ID)

        (record,) = caplog.records
        assert isinstance(record.exc_info[1], OperationalError)


class TestWorkerLoop:
    def test_every_scan_in_a_process_runs_on_one_loop(self, worker_loop):
        async def running_loop():
            return asyncio.get_running_loop()

        first = worker_loop.run(running_loop())
        second = worker_loop.run(running_loop())

        assert first is second
        assert not first.is_closed()

    def test_a_forked_child_starts_its_own_loop(self, worker_loop):
        async def running_loop():
            return asyncio.get_running_loop()

        parent = worker_loop.run(running_loop())
        with patch("receipts.tasks.os.getpid", return_value=os.getpid() + 1):
            child = worker_loop.run(running_loop())

        assert child is not parent

    def test_a_closed_loop_is_replaced(self, worker_loop):
        loop = worker_loop.get()
        loop.close()

        assert worker_loop.get() is not loop
        assert not worker_loop.get().is_closed()

    def test_an_error_inside_the_scan_propagates(self, worker_loop):
        async def failing():
            raise UnexpectedModelBehavior("Exceeded maximum retries")

        with pytest.raises(UnexpectedModelBehavior):
            worker_loop.run(failing())

    def test_an_interrupted_loop_cancels_the_scan_before_the_error_propagates(
        self, worker_loop
    ):
        """The soft time limit raises from a signal handler while the loop waits:
        the scan is cancelled and cleaned up, not left to resume later."""
        cleaned_up = []

        async def slow_scan():
            try:
                await asyncio.sleep(10)
            finally:
                cleaned_up.append(True)

        def soft_time_limit(signum, frame):
            raise SoftTimeLimitExceeded()

        previous = signal.signal(signal.SIGALRM, soft_time_limit)
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.05)
            with pytest.raises(SoftTimeLimitExceeded):
                worker_loop.run(slow_scan())
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

        assert cleaned_up == [True]
        assert asyncio.all_tasks(worker_loop.get()) == set()

        async def next_scan():
            return "next"

        assert worker_loop.run(next_scan()) == "next"


def test_tasks_have_stable_names():
    """The web service publishes them by these names to an older worker too."""
    assert process_scan.name == "receipts.process_scan"
    assert notify_scan.name == "receipts.notify_scan"
    assert destroy_photo.name == "receipts.destroy_photo"
    assert tasks.MAX_CLAIMS == 3
    assert tasks.RETRY_COUNTDOWNS == (15, 60)
