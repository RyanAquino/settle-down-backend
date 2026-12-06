"""The web side of background scans, with the store, the host and the broker mocked.

What the store does is tested in ``test_scan_store.py`` and
``test_scan_decisions.py``; these tests pin the order of the steps an upload
takes, how every failure becomes "try again", and which photos are destroyed.

``PHOTO_SHA256`` is the sha256 of ``b"jpeg-bytes"``: a replay is recognised by
the photo's digest.
"""

import logging
from unittest.mock import MagicMock, call, patch

import pytest
import redis
from celery.exceptions import OperationalError
from cloudinary.exceptions import AuthorizationRequired, GeneralError, RateLimited
from cloudinary.exceptions import Error as CloudinaryError

from receipts import scan_jobs
from receipts.image_hosting import HostedPhoto, PhotoRefusedError
from receipts.scan_jobs import (
    RETRY_AFTER_HOSTING,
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
    ContendedError,
    Discarded,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
)
from receipts.tasks import destroy_photo, process_scan

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42+09:00"
PHOTO_SHA256 = "0111dbc398b94eacda6759809c050530868ee7e313b3381c2f95ce8b55331c50"
QUEUED = ScanRecord("queued", CAPTURED_AT, None)
READY = ScanRecord("ready", CAPTURED_AT, "{}")
HOSTED = HostedPhoto(url="https://res.cloudinary.com/r.jpg", public_id="r")
NEW = Accepted(QUEUED, created=True, needs_message=True)


@pytest.fixture
def steps():
    """The store, the host, the publish and the destroy, on one mock in order.

    The store finds every ID new and the host takes every photo, unless a test
    says otherwise.
    """
    steps = MagicMock()
    steps.recognise.return_value = None
    steps.host.return_value = HOSTED
    with (
        patch("receipts.scan_jobs.scan_store.recognise", steps.recognise),
        patch("receipts.scan_jobs.image_hosting.cloudinary_upload_file", steps.host),
        patch("receipts.scan_jobs.scan_store.accept", steps.accept),
        patch("receipts.scan_jobs.scan_store.confirm", steps.confirm),
        patch("receipts.scan_jobs.scan_store.lookup", steps.lookup),
        patch("receipts.scan_jobs._publish", steps.publish),
        patch("receipts.scan_jobs.destroy_later", steps.destroy),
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
    def test_a_new_scan_is_hosted_stored_published_then_confirmed(self, steps):
        steps.accept.return_value = NEW
        steps.confirm.return_value = QUEUED

        submitted = _submit(captured_label="7:05 PM")

        assert submitted == Submitted(record=QUEUED, created=True)
        assert steps.mock_calls == [
            call.recognise(OWNER, SCAN_ID, digest=PHOTO_SHA256),
            call.host(b"jpeg-bytes", "receipt.jpg"),
            call.accept(
                OWNER,
                SCAN_ID,
                digest=PHOTO_SHA256,
                photo_url=HOSTED.url,
                photo_id=HOSTED.public_id,
                captured_at=CAPTURED_AT,
                captured_label="7:05 PM",
            ),
            call.publish(OWNER, SCAN_ID),
            call.confirm(OWNER, SCAN_ID),
        ]

    def test_a_replay_that_needs_no_message_answers_what_was_stored(self, steps):
        steps.recognise.return_value = Accepted(
            READY, created=False, needs_message=False
        )

        submitted = _submit()

        assert submitted == Submitted(record=READY, created=False)
        assert steps.mock_calls == [call.recognise(OWNER, SCAN_ID, digest=PHOTO_SHA256)]

    def test_a_replay_of_a_stuck_scan_publishes_again_without_hosting(self, steps):
        steps.recognise.return_value = Accepted(
            QUEUED, created=False, needs_message=True
        )
        steps.confirm.return_value = QUEUED

        assert _submit().created is False
        assert steps.mock_calls == [
            call.recognise(OWNER, SCAN_ID, digest=PHOTO_SHA256),
            call.publish(OWNER, SCAN_ID),
            call.confirm(OWNER, SCAN_ID),
        ]

    @pytest.mark.parametrize("error", [ScanConflictError, ScanDeletedError])
    def test_a_known_id_refused_hosts_nothing(self, steps, error):
        steps.recognise.side_effect = error

        with pytest.raises(error):
            _submit()
        assert steps.mock_calls == [call.recognise(OWNER, SCAN_ID, digest=PHOTO_SHA256)]

    def test_an_id_another_upload_took_meanwhile_destroys_the_photo_just_hosted(
        self, steps
    ):
        """A concurrent upload of the same photo stored the scan first."""
        steps.accept.return_value = Accepted(READY, created=False, needs_message=False)

        submitted = _submit()

        assert submitted == Submitted(record=READY, created=False)
        steps.destroy.assert_called_once_with("r")
        steps.publish.assert_not_called()

    def test_an_id_taken_meanwhile_that_needs_a_message_still_gets_one(self, steps):
        steps.accept.return_value = Accepted(QUEUED, created=False, needs_message=True)
        steps.confirm.return_value = QUEUED

        assert _submit() == Submitted(record=QUEUED, created=False)
        steps.destroy.assert_called_once_with("r")
        steps.publish.assert_called_once_with(OWNER, SCAN_ID)

    @pytest.mark.parametrize("error", [ScanConflictError, ScanDeletedError])
    def test_an_id_refused_meanwhile_destroys_the_photo_just_hosted(self, steps, error):
        """Another photo was uploaded under the ID first, or it was deleted."""
        steps.accept.side_effect = error

        with pytest.raises(error):
            _submit()
        steps.destroy.assert_called_once_with("r")
        steps.publish.assert_not_called()

    def test_an_id_others_kept_changing_destroys_the_photo_and_asks_to_try_again(
        self, steps, caplog
    ):
        """Other requests changed the scan between the accept's read and its
        write on every try, so the accept wrote nothing and no scan refers to
        the photo just hosted. The phone sends the same photo again."""
        error = ContendedError("Another client changed the key")
        steps.accept.side_effect = error

        with (
            caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE == 5
        assert raised.value.__cause__ is error
        (record,) = caplog.records
        assert record.exc_info[1] is error
        steps.destroy.assert_called_once_with("r")
        steps.publish.assert_not_called()

    def test_a_new_scan_keeps_its_photo(self, steps):
        steps.accept.return_value = NEW
        steps.confirm.return_value = QUEUED

        _submit()

        steps.destroy.assert_not_called()

    def test_a_scan_deleted_before_its_confirmation_is_deleted(self, steps):
        steps.accept.return_value = NEW
        steps.confirm.side_effect = ScanDeletedError

        with pytest.raises(ScanDeletedError):
            _submit()

    @pytest.mark.parametrize(
        "error",
        [
            CloudinaryError("Socket error: timed out"),
            GeneralError("down"),
            RateLimited("slow down"),
            AuthorizationRequired("Invalid Signature"),
            RuntimeError("Cloudinary is down"),
            ValueError("Must supply api_key"),
        ],
    )
    def test_a_host_that_fails_asks_to_wait_longer(self, steps, error, caplog):
        """Every retry sends the whole photo again, so not too soon."""
        steps.host.side_effect = error

        with (
            caplog.at_level(logging.ERROR, logger="receipts.scan_jobs"),
            pytest.raises(ScanUnavailableError) as raised,
        ):
            _submit()

        assert raised.value.retry_after == RETRY_AFTER_HOSTING == 30
        assert raised.value.__cause__ is error
        steps.accept.assert_not_called()
        steps.publish.assert_not_called()
        (record,) = caplog.records
        assert record.getMessage() == f"Could not host the photo of scan {SCAN_ID}"
        assert record.exc_info[1] is error

    def test_a_photo_the_host_refuses_is_refused_without_a_retry(self, steps, caplog):
        """No retry of the same bytes can be hosted, so the phone must not wait
        and send them again: it asks for another photo."""
        error = PhotoRefusedError("File size too large")
        steps.host.side_effect = error

        with (
            caplog.at_level(logging.WARNING, logger="receipts.scan_jobs"),
            pytest.raises(PhotoRefusedError) as raised,
        ):
            _submit()

        assert raised.value is error
        steps.accept.assert_not_called()
        steps.publish.assert_not_called()
        steps.destroy.assert_not_called()
        (record,) = caplog.records
        assert record.levelno == logging.WARNING
        assert record.getMessage() == (
            f"Cloudinary refused the photo of scan {SCAN_ID}: File size too large"
        )
        assert record.exc_info is None

    @pytest.mark.parametrize(
        ("step", "error"),
        [
            ("recognise", redis.ConnectionError("refused")),
            ("accept", redis.ConnectionError("refused")),
            ("accept", redis.ResponseError("OOM command not allowed")),
            ("publish", OperationalError("broker down")),
            ("confirm", redis.TimeoutError("slow")),
            ("confirm", ContendedError("Another client changed the key")),
            ("confirm", KeyError(SCAN_ID)),
        ],
    )
    def test_any_failure_on_the_way_asks_to_try_again(self, steps, step, error, caplog):
        steps.accept.return_value = NEW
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
        steps.destroy.assert_not_called()


class TestScanStatus:
    def test_a_scan_that_is_not_stuck_is_only_read(self, steps):
        steps.lookup.return_value = (READY, False)

        assert scan_status(OWNER, SCAN_ID) == READY
        steps.lookup.assert_called_once_with(OWNER, SCAN_ID)
        steps.publish.assert_not_called()
        steps.confirm.assert_not_called()

    def test_a_stuck_scan_is_queued_again(self, steps, caplog):
        steps.lookup.return_value = (ScanRecord("processing", CAPTURED_AT, None), True)
        steps.confirm.return_value = QUEUED

        with caplog.at_level(logging.WARNING, logger="receipts.scan_jobs"):
            assert scan_status(OWNER, SCAN_ID) == QUEUED

        steps.publish.assert_called_once_with(OWNER, SCAN_ID)
        steps.confirm.assert_called_once_with(OWNER, SCAN_ID)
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


class TestDiscard:
    @pytest.mark.parametrize("status", ["queued", "processing", "unreadable", "failed"])
    def test_a_scan_without_a_receipt_has_its_photo_destroyed(self, status):
        """An unfinished scan's photo never becomes a receipt. An unreadable or
        failed one's was destroyed when it ended, unless that run ended between
        its commit and the destroy: destroying it again changes nothing."""
        with (
            patch(
                "receipts.scan_jobs.scan_store.delete",
                return_value=Discarded(status, "r"),
            ) as delete,
            patch("receipts.scan_jobs.destroy_later") as destroy,
        ):
            discard_scan(OWNER, SCAN_ID)

        delete.assert_called_once_with(OWNER, SCAN_ID)
        destroy.assert_called_once_with("r")

    @pytest.mark.parametrize(
        "discarded",
        [
            Discarded("ready", "r"),
            Discarded("needs_review", "r"),
            Discarded("processing", None),
            Discarded("failed", None),
            Discarded("deleted", None),
            Discarded(None, None),
        ],
        ids=[
            "ready",
            "needs_review",
            "stored-by-an-earlier-redis",
            "failed-stored-by-an-earlier-redis",
            "deleted",
            "unknown",
        ],
    )
    def test_any_other_scan_keeps_its_photo(self, discarded):
        """A receipt's photo is the image the app files to Settle Up, and the
        store names no photo for a scan an earlier Redis process stored."""
        with (
            patch("receipts.scan_jobs.scan_store.delete", return_value=discarded),
            patch("receipts.scan_jobs.destroy_later") as destroy,
        ):
            discard_scan(OWNER, SCAN_ID)

        destroy.assert_not_called()

    def test_an_unreachable_redis_asks_to_try_again_and_destroys_nothing(self):
        with (
            patch(
                "receipts.scan_jobs.scan_store.delete",
                side_effect=redis.ConnectionError("refused"),
            ),
            patch("receipts.scan_jobs.destroy_later") as destroy,
            pytest.raises(ScanUnavailableError) as raised,
        ):
            discard_scan(OWNER, SCAN_ID)

        assert raised.value.retry_after == RETRY_AFTER_UNAVAILABLE
        destroy.assert_not_called()

    def test_a_destroy_that_cannot_be_queued_still_discards(self, caplog):
        """The real ``destroy_later``: a broker failure is only logged."""
        with (
            patch(
                "receipts.scan_jobs.scan_store.delete",
                return_value=Discarded("queued", "r"),
            ),
            patch.object(
                destroy_photo, "apply_async", side_effect=OperationalError("down")
            ),
            caplog.at_level(logging.ERROR, logger="receipts.tasks"),
        ):
            discard_scan(OWNER, SCAN_ID)

        (record,) = caplog.records
        assert record.getMessage() == "Could not queue the destruction of photo r"


class TestPushTokens:
    @pytest.mark.parametrize(
        ("function", "args", "store_function", "store_args"),
        [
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
