"""The web side of background scans, with the scan store and the broker mocked.

What the scripts do is tested in ``test_scan_store.py``; these tests pin the
order of the steps an upload takes and how every failure becomes "try again".
"""

import logging
from unittest.mock import MagicMock, call, patch

import pytest
import redis
from celery.exceptions import OperationalError

from receipts import scan_jobs
from receipts.scan_jobs import (
    RETRY_AFTER_FULL,
    RETRY_AFTER_UNAVAILABLE,
    ScanUnavailableError,
    Submitted,
    discard_scan,
    forget_push_token,
    register_push_token,
    scan_status,
    submit_scan,
)
from receipts.scan_store import (
    Accepted,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    ScanStoreFullError,
)
from receipts.tasks import process_scan

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42+09:00"
# sha256 of b"jpeg-bytes": a replay is recognised by the photo's digest.
PHOTO_SHA256 = "0111dbc398b94eacda6759809c050530868ee7e313b3381c2f95ce8b55331c50"
QUEUED = ScanRecord("queued", CAPTURED_AT, None)
READY = ScanRecord("ready", CAPTURED_AT, "{}")


@pytest.fixture
def steps():
    """The store and the publish, attached to one mock to see their order."""
    steps = MagicMock()
    connection = steps.connection
    steps.pinned.return_value.__enter__.return_value = connection
    steps.wait_for_disk.return_value = True
    with (
        patch("receipts.scan_jobs.scan_store.pinned", steps.pinned),
        patch("receipts.scan_jobs.scan_store.check_aof", steps.check_aof),
        patch("receipts.scan_jobs.scan_store.accept", steps.accept),
        patch("receipts.scan_jobs.scan_store.confirm", steps.confirm),
        patch("receipts.scan_jobs.scan_store.wait_for_disk", steps.wait_for_disk),
        patch("receipts.scan_jobs.scan_store.lookup", steps.lookup),
        patch("receipts.scan_jobs._publish", steps.publish),
    ):
        yield steps


def _submit(captured_label=None):
    return submit_scan(
        OWNER,
        SCAN_ID,
        photo=b"jpeg-bytes",
        filename="receipt.jpg",
        captured_at=CAPTURED_AT,
        captured_label=captured_label,
    )


class TestSubmitScan:
    def test_a_new_scan_is_published_then_confirmed_on_disk(self, steps):
        steps.accept.return_value = Accepted(QUEUED, created=True, needs_message=True)
        steps.confirm.return_value = QUEUED

        submitted = _submit(captured_label="7:05 PM")

        assert submitted == Submitted(record=QUEUED, created=True)
        connection = steps.connection
        assert [c for c in steps.mock_calls if not c[0].startswith("pinned")] == [
            call.check_aof(connection),
            call.accept(
                connection,
                OWNER,
                SCAN_ID,
                photo=b"jpeg-bytes",
                digest=PHOTO_SHA256,
                filename="receipt.jpg",
                captured_at=CAPTURED_AT,
                captured_label="7:05 PM",
            ),
            call.publish(OWNER, SCAN_ID),
            call.confirm(connection, OWNER, SCAN_ID, published=True),
            call.wait_for_disk(connection),
        ]

    def test_a_replay_that_needs_no_message_is_only_confirmed(self, steps):
        steps.accept.return_value = Accepted(READY, created=False, needs_message=False)
        steps.confirm.return_value = READY

        submitted = _submit()

        assert submitted == Submitted(record=READY, created=False)
        steps.publish.assert_not_called()
        steps.confirm.assert_called_once_with(
            steps.connection, OWNER, SCAN_ID, published=False
        )
        steps.wait_for_disk.assert_called_once_with(steps.connection)

    def test_a_replay_of_a_stuck_scan_publishes_again(self, steps):
        steps.accept.return_value = Accepted(QUEUED, created=False, needs_message=True)
        steps.confirm.return_value = QUEUED

        assert _submit().created is False
        steps.publish.assert_called_once_with(OWNER, SCAN_ID)

    @pytest.mark.parametrize("error", [ScanConflictError, ScanDeletedError])
    def test_refusals_propagate(self, steps, error):
        steps.accept.side_effect = error

        with pytest.raises(error):
            _submit()
        steps.publish.assert_not_called()

    def test_a_scan_deleted_before_its_confirmation_is_deleted(self, steps):
        steps.accept.return_value = Accepted(QUEUED, created=True, needs_message=True)
        steps.confirm.side_effect = ScanDeletedError

        with pytest.raises(ScanDeletedError):
            _submit()

    def test_a_full_store_asks_to_wait_longer(self, steps, caplog):
        steps.accept.side_effect = ScanStoreFullError

        with (
            caplog.at_level(logging.WARNING, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_FULL == 30
        steps.publish.assert_not_called()
        assert "pending-bytes cap" in caplog.text

    @pytest.mark.parametrize(
        ("step", "error"),
        [
            ("pinned", redis.ConnectionError("refused")),
            ("check_aof", redis.ConnectionError("refused")),
            ("accept", redis.ConnectionError("refused")),
            ("accept", redis.ResponseError("OOM command not allowed")),
            ("publish", OperationalError("broker down")),
            ("confirm", redis.TimeoutError("slow")),
            ("confirm", KeyError(SCAN_ID)),
            ("wait_for_disk", redis.ResponseError("WAITAOF needs appendonly")),
        ],
    )
    def test_any_failure_on_the_way_asks_to_try_again(self, steps, step, error, caplog):
        steps.accept.return_value = Accepted(QUEUED, created=True, needs_message=True)
        getattr(steps, step).side_effect = error

        with (
            caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE == 5
        assert raised.value.__cause__ is error
        (record,) = caplog.records
        assert record.exc_info[1] is error

    @pytest.mark.parametrize(
        "error",
        [
            redis.ResponseError(
                "WAITAOF cannot be used when numlocal is set but appendonly is "
                "disabled."
            ),
            redis.ResponseError("unknown command 'WAITAOF'"),
        ],
        ids=["no-aof", "before-7.2"],
    )
    def test_a_redis_that_cannot_confirm_writes_on_disk_stores_nothing(
        self, steps, error, caplog
    ):
        """Without the preflight, the scan was stored and read, and every
        upload of it still answered 503."""
        steps.check_aof.side_effect = error

        with (
            caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE
        assert raised.value.__cause__ is error
        steps.accept.assert_not_called()
        steps.publish.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Refused scan {SCAN_ID}: Redis cannot confirm writes on disk ({error}); "
            "it needs appendonly yes and Redis 7.2 or later"
        )

    def test_writes_not_confirmed_on_disk_ask_to_try_again(self, steps, caplog):
        steps.accept.return_value = Accepted(QUEUED, created=True, needs_message=True)
        steps.wait_for_disk.return_value = False

        with (
            caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE
        assert "on disk" in caplog.text


class TestScanStatus:
    def test_a_scan_that_is_not_stuck_is_only_read(self, steps):
        steps.lookup.return_value = (READY, False)

        assert scan_status(OWNER, SCAN_ID) == READY
        steps.lookup.assert_called_once_with(steps.connection, OWNER, SCAN_ID)
        steps.publish.assert_not_called()
        steps.confirm.assert_not_called()

    def test_a_stuck_scan_is_queued_again(self, steps, caplog):
        steps.lookup.return_value = (ScanRecord("processing", CAPTURED_AT, None), True)
        steps.confirm.return_value = QUEUED

        with caplog.at_level(logging.WARNING, logger="receipts.scan_jobs"):
            assert scan_status(OWNER, SCAN_ID) == QUEUED

        steps.publish.assert_called_once_with(OWNER, SCAN_ID)
        steps.confirm.assert_called_once_with(
            steps.connection, OWNER, SCAN_ID, published=True
        )
        assert "Queued stuck scan" in caplog.text

    def test_a_requeue_that_cannot_be_published_waits_for_the_next_check(
        self, steps, caplog
    ):
        steps.lookup.return_value = (QUEUED, True)
        steps.publish.side_effect = OperationalError("broker down")

        with caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"):
            assert scan_status(OWNER, SCAN_ID) == QUEUED

        steps.confirm.assert_not_called()
        assert "Could not queue stuck scan" in caplog.text

    @pytest.mark.parametrize("error", [KeyError(SCAN_ID), ScanDeletedError()])
    def test_unknown_and_deleted_scans_propagate(self, steps, error):
        steps.lookup.side_effect = error

        with pytest.raises(type(error)):
            scan_status(OWNER, SCAN_ID)

    def test_an_unreachable_redis_asks_to_try_again(self, steps):
        steps.lookup.side_effect = redis.ConnectionError("refused")

        with pytest.raises(ScanUnavailableError) as raised:
            scan_status(OWNER, SCAN_ID)

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE


class TestDiscardAndPushTokens:
    @pytest.mark.parametrize(
        ("function", "args", "store_function", "store_args"),
        [
            (discard_scan, (OWNER, SCAN_ID), "delete", (OWNER, SCAN_ID)),
            (
                register_push_token,
                (OWNER, "ExponentPushToken[a]"),
                "set_push_token",
                (OWNER, "ExponentPushToken[a]"),
            ),
            (forget_push_token, (OWNER,), "forget_push_token", (OWNER,)),
        ],
    )
    def test_each_calls_the_store_and_maps_a_redis_error(
        self, function, args, store_function, store_args
    ):
        with patch(f"receipts.scan_jobs.scan_store.{store_function}") as stored:
            function(*args)
            stored.assert_called_once_with(*store_args)

            stored.side_effect = redis.ConnectionError("refused")
            with pytest.raises(ScanUnavailableError) as raised:
                function(*args)

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE


def test_publishing_queues_the_process_scan_task():
    with patch.object(process_scan, "apply_async") as apply_async:
        scan_jobs._publish(OWNER, SCAN_ID)

    apply_async.assert_called_once_with(args=(OWNER, SCAN_ID))
