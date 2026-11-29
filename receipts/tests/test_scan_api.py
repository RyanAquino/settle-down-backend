"""The background scan routes over HTTP.

Requests go through Django's test ``Client``, so the URL conf, middleware
(including the one that parses multipart bodies on PUT) and bearer auth run.
The first tests mock the web side of the scan store (``receipts.scan_jobs``)
to pin every status code; the ones marked ``redis`` run the routes on a real
Redis, with the Celery worker's task called in this process and Cloudinary
mocked at the edge of ``receipts.image_hosting``.
"""

import hashlib
import json
import logging
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
import redis
import requests
from billiard.exceptions import SoftTimeLimitExceeded
from celery.exceptions import Retry
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.test.client import encode_multipart
from pydantic import ValidationError
from pydantic_ai import UnexpectedModelBehavior

from receipts import scan_store
from receipts.image_hosting import (
    HostedPhoto,
    PhotoRefusedError,
    cloudinary_upload_file,
)
from receipts.scan_jobs import ScanUnavailableError, Submitted
from receipts.scan_store import ScanConflictError, ScanDeletedError, ScanRecord
from receipts.tasks import notify_scan, process_scan
from receipts.transcription import ReceiptScan

TOKEN = "test-app-token"
OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
OTHER_OWNER = "3b4c5d6e-7f80-4912-a3b4-c5d6e7f80912"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"
SCAN_URL = f"/api/v1/receipts/scans/{SCAN_ID}"
PUSH_TOKEN_URL = "/api/v1/receipts/push-token"


def _headers(owner=OWNER):
    return {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}", "HTTP_X_INSTALLATION_ID": owner}


@pytest.fixture(autouse=True)
def _app_token():
    with override_settings(APP_AUTH=TOKEN):
        yield


@pytest.fixture(autouse=True)
def _no_real_catbox_upload():
    """Fail a test that would upload to the real catbox.moe (see test_api.py)."""
    with patch(
        "receipts.image_hosting.catbox_upload_file",
        side_effect=AssertionError("a test reached the real catbox.moe upload"),
    ):
        yield


def _photo(data=b"jpeg-bytes"):
    return SimpleUploadedFile("receipt.jpg", data, content_type="image/jpeg")


def _put(
    client,
    data=b"jpeg-bytes",
    captured_at=CAPTURED_AT,
    url=SCAN_URL,
    captured_label=None,
    **kw,
):
    """PUT a multipart upload, which Django's test client only builds for POST."""
    fields = {"file": _photo(data), "captured_at": captured_at}
    if captured_label is not None:
        fields["captured_label"] = captured_label
    return client.put(
        url,
        encode_multipart("BoUnDaRy", fields),
        content_type="multipart/form-data; boundary=BoUnDaRy",
        **kw.pop("headers", _headers()),
    )


QUEUED = ScanRecord("queued", CAPTURED_AT, None)
# A finished scan's receipt as the worker stores it (OCRReceiptPostOut as JSON).
STORED_RECEIPT = {
    "receipt_items": [
        {
            "english_name": "Onigiri",
            "japanese_name": "おにぎり",
            "item_order": 1,
            "cost": 300.0,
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
    "receipt_image_url": "https://res.cloudinary.com/r.jpg",
    "decimal_places": 0,
    "currency": "JPY",
    "adjustments": [],
    "tax_lines": [],
    "reconciliation": {"status": "reconciled", "difference": 0.0},
}


def _scan_body(status="queued", receipt=None):
    return {
        "scan_id": SCAN_ID,
        "status": status,
        "captured_at": CAPTURED_AT,
        "receipt": receipt,
    }


@pytest.fixture
def jobs():
    with (
        patch("receipts.api.submit_scan") as submit,
        patch("receipts.api.scan_status") as status,
        patch("receipts.api.discard_scan") as discard,
        patch("receipts.api.register_push_token") as register,
        patch("receipts.api.forget_push_token") as forget,
    ):
        yield SimpleNamespace(
            submit=submit,
            status=status,
            discard=discard,
            register=register,
            forget=forget,
        )


class TestUpload:
    def test_a_new_scan_is_accepted(self, client, jobs):
        jobs.submit.return_value = Submitted(record=QUEUED, created=True)

        response = _put(client)

        assert response.status_code == 202
        assert response.json() == _scan_body()
        jobs.submit.assert_called_once_with(
            OWNER,
            SCAN_ID,
            photo=b"jpeg-bytes",
            filename="receipt.jpg",
            captured_at=CAPTURED_AT,
            captured_label=None,
        )

    @pytest.mark.parametrize("label", ["12:05 AM", "0:05", "午前0:05", ""])
    def test_the_phone_can_say_how_it_shows_the_capture_time(self, client, jobs, label):
        jobs.submit.return_value = Submitted(record=QUEUED, created=True)

        response = _put(client, captured_label=label)

        assert response.status_code == 202
        assert jobs.submit.call_args.kwargs["captured_label"] == label

    @pytest.mark.parametrize("label", ["x" * 33, "12:05\nAM", "\x00"])
    def test_a_capture_time_label_that_is_not_one_short_line_is_refused(
        self, client, jobs, label
    ):
        response = _put(client, captured_label=label)

        assert response.status_code == 422
        jobs.submit.assert_not_called()

    def test_a_replay_answers_with_the_current_state(self, client, jobs):
        jobs.submit.return_value = Submitted(
            record=ScanRecord("processing", CAPTURED_AT, None), created=False
        )

        response = _put(client)

        assert response.status_code == 200
        assert response.json() == _scan_body("processing")

    def test_ids_are_read_as_uuids(self, client, jobs):
        jobs.submit.return_value = Submitted(record=QUEUED, created=True)

        _put(
            client,
            url=f"/api/v1/receipts/scans/{SCAN_ID.upper()}",
            headers=_headers(OWNER.upper()),
        )

        owner, scan_id = jobs.submit.call_args.args
        assert (owner, scan_id) == (OWNER, SCAN_ID)

    @pytest.mark.parametrize(
        ("error", "status_code", "detail"),
        [
            (ScanConflictError(), 409, "A different photo"),
            (ScanDeletedError(), 410, "deleted"),
        ],
    )
    def test_refusals(self, client, jobs, error, status_code, detail):
        jobs.submit.side_effect = error

        response = _put(client)

        assert response.status_code == status_code
        assert detail in response.json()["detail"]

    @pytest.mark.parametrize("retry_after", [5, 30])
    def test_try_again_later_says_when(self, client, jobs, retry_after):
        jobs.submit.side_effect = ScanUnavailableError(
            "Scans cannot be accepted right now.", retry_after=retry_after
        )

        response = _put(client)

        assert response.status_code == 503
        assert response["Retry-After"] == str(retry_after)
        assert response.json() == {"detail": "Scans cannot be accepted right now."}

    def test_a_photo_the_host_refuses_is_too_large_for_good(self, client, jobs):
        """413 is the answer the phone already treats as final: it asks for
        another photo instead of sending the same bytes again."""
        jobs.submit.side_effect = PhotoRefusedError("File size too large")

        response = _put(client)

        assert response.status_code == 413
        assert response.json() == {"detail": "The photo host refused this photo."}
        assert "Retry-After" not in response

    @override_settings(RECEIPT_IMAGE_MAX_BYTES=len(b"jpeg-bytes") - 1)
    def test_a_photo_over_the_size_limit_is_refused_before_it_is_stored(
        self, client, jobs
    ):
        response = _put(client)

        assert response.status_code == 413
        assert "larger than" in response.json()["detail"]
        jobs.submit.assert_not_called()

    @pytest.mark.parametrize(
        "captured_at",
        [
            "2026-11-28T19:05:42",  # no offset
            "2026-11-28",
            "yesterday",
            "",
            "2026-11-28T19:05:42+09:00" + " " * 50,
        ],
    )
    def test_the_capture_time_needs_a_utc_offset(self, client, jobs, captured_at):
        response = _put(client, captured_at=captured_at)

        assert response.status_code == 422
        jobs.submit.assert_not_called()

    @pytest.mark.parametrize(
        "captured_at",
        [
            "2026-11-28T19:05:42+09:00:30",
            "2026-11-28T19:05:42+23:59:59",
            "2026-11-28T19:05:42-23:59:59.999999",
        ],
    )
    def test_the_capture_time_offset_is_in_whole_minutes(
        self, client, jobs, captured_at
    ):
        """An ISO 8601 offset has no seconds, and a receipt cannot be dated by one.

        Python reads such an offset, but a receipt dated by it keeps only its
        minutes: the date moves, and ``-23:59:59.999999`` is stored as -24:00,
        which cannot be read back, so the finished scan would answer failed.
        """
        response = _put(client, captured_at=captured_at)

        assert response.status_code == 422
        assert "whole minutes" in json.dumps(response.json())
        jobs.submit.assert_not_called()

    @pytest.mark.parametrize(
        "captured_at",
        ["2026-11-28T10:05:42Z", "2026-11-28T19:05:42+09:00", CAPTURED_AT],
    )
    def test_the_capture_time_is_kept_as_sent(self, client, jobs, captured_at):
        jobs.submit.return_value = Submitted(
            record=ScanRecord("queued", captured_at, None), created=True
        )

        response = _put(client, captured_at=captured_at)

        assert response.status_code == 202
        assert jobs.submit.call_args.kwargs["captured_at"] == captured_at
        assert response.json()["captured_at"] == captured_at

    def test_needs_a_photo(self, client, jobs):
        response = client.put(
            SCAN_URL,
            encode_multipart("BoUnDaRy", {"captured_at": CAPTURED_AT}),
            content_type="multipart/form-data; boundary=BoUnDaRy",
            **_headers(),
        )

        assert response.status_code == 422
        jobs.submit.assert_not_called()


class TestOwnerHeader:
    @pytest.mark.parametrize(
        "request_scan",
        [
            lambda client, headers: _put(client, headers=headers),
            lambda client, headers: client.get(SCAN_URL, **headers),
            lambda client, headers: client.delete(SCAN_URL, **headers),
            lambda client, headers: client.put(
                PUSH_TOKEN_URL,
                {"expo_push_token": "ExponentPushToken[a]"},
                content_type="application/json",
                **headers,
            ),
            lambda client, headers: client.delete(PUSH_TOKEN_URL, **headers),
        ],
        ids=["put-scan", "get-scan", "delete-scan", "put-token", "delete-token"],
    )
    @pytest.mark.parametrize(
        "owner", [None, "", "not-a-uuid", "0f8fad5b-d9cb-469f-a165"]
    )
    def test_every_route_needs_an_installation_uuid(
        self, client, jobs, request_scan, owner
    ):
        headers = _headers()
        if owner is None:
            del headers["HTTP_X_INSTALLATION_ID"]
        else:
            headers["HTTP_X_INSTALLATION_ID"] = owner

        response = request_scan(client, headers)

        assert response.status_code == 422
        for job in vars(jobs).values():
            job.assert_not_called()

    def test_the_scan_id_must_be_a_uuid(self, client, jobs):
        response = client.get("/api/v1/receipts/scans/not-a-uuid", **_headers())

        assert response.status_code == 422
        jobs.status.assert_not_called()

    @pytest.mark.parametrize(
        "request_scan",
        [
            lambda client: _put(client, headers={"HTTP_X_INSTALLATION_ID": OWNER}),
            lambda client: client.get(SCAN_URL, HTTP_X_INSTALLATION_ID=OWNER),
            lambda client: client.delete(PUSH_TOKEN_URL, HTTP_X_INSTALLATION_ID=OWNER),
        ],
    )
    def test_the_routes_need_the_app_token(self, client, jobs, request_scan):
        assert request_scan(client).status_code == 401


class TestStatus:
    def test_a_scan_still_going(self, client, jobs):
        jobs.status.return_value = ScanRecord("processing", CAPTURED_AT, None)

        response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 200
        assert response.json() == _scan_body("processing")
        jobs.status.assert_called_once_with(OWNER, SCAN_ID)

    @pytest.mark.parametrize("status", ["unreadable", "failed"])
    def test_a_scan_that_ended_without_a_receipt(self, client, jobs, status):
        jobs.status.return_value = ScanRecord(status, CAPTURED_AT, None)

        response = client.get(SCAN_URL, **_headers())

        assert response.json() == _scan_body(status)

    @pytest.mark.parametrize("status", ["ready", "needs_review"])
    def test_a_finished_scan_answers_with_its_receipt(self, client, jobs, status):
        jobs.status.return_value = ScanRecord(
            status, CAPTURED_AT, json.dumps(STORED_RECEIPT)
        )

        response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 200
        assert response.json() == _scan_body(status, STORED_RECEIPT)

    def test_a_receipt_stored_before_currency_was_read_answers_without_one(
        self, client, jobs
    ):
        """An optional field added later keeps every stored result readable."""
        before = {k: v for k, v in STORED_RECEIPT.items() if k != "currency"}
        jobs.status.return_value = ScanRecord("ready", CAPTURED_AT, json.dumps(before))

        response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 200
        assert response.json() == _scan_body("ready", {**before, "currency": None})

    @pytest.mark.parametrize(
        "receipt_json",
        [
            # Stored before a deploy added a required response field.
            json.dumps(
                {k: v for k, v in STORED_RECEIPT.items() if k != "decimal_places"}
            ),
            json.dumps({**STORED_RECEIPT, "reconciliation": {"status": "reconciled"}}),
            "not json",
        ],
        ids=["missing-field", "missing-nested-field", "not-json"],
    )
    def test_a_stored_receipt_this_version_cannot_read_is_a_failed_scan(
        self, client, jobs, receipt_json, caplog
    ):
        """The phone then uploads the photo again under a new scan ID."""
        jobs.status.return_value = ScanRecord("ready", CAPTURED_AT, receipt_json)

        with caplog.at_level(logging.ERROR, logger="receipts.api"):
            response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 200
        assert response.json() == _scan_body("failed")
        (record,) = caplog.records
        assert record.getMessage() == (
            f"Scan {SCAN_ID} has a stored receipt this version cannot read; "
            "answering it as failed"
        )
        assert isinstance(record.exc_info[1], ValidationError)

    def test_an_upload_replay_reads_the_stored_receipt_the_same_way(self, client, jobs):
        jobs.submit.return_value = Submitted(
            record=ScanRecord("ready", CAPTURED_AT, "{}"), created=False
        )

        response = _put(client)

        assert response.status_code == 200
        assert response.json() == _scan_body("failed")

    def test_unknown_or_expired(self, client, jobs):
        jobs.status.side_effect = KeyError(SCAN_ID)

        response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 404
        assert "No scan" in response.json()["detail"]

    def test_deleted(self, client, jobs):
        jobs.status.side_effect = ScanDeletedError

        assert client.get(SCAN_URL, **_headers()).status_code == 410

    def test_try_again_later(self, client, jobs):
        jobs.status.side_effect = ScanUnavailableError("down", retry_after=5)

        response = client.get(SCAN_URL, **_headers())

        assert response.status_code == 503
        assert response["Retry-After"] == "5"


class TestDelete:
    def test_always_no_content(self, client, jobs):
        response = client.delete(SCAN_URL, **_headers())

        assert response.status_code == 204
        assert response.content == b""
        jobs.discard.assert_called_once_with(OWNER, SCAN_ID)

    def test_try_again_later(self, client, jobs):
        jobs.discard.side_effect = ScanUnavailableError("down", retry_after=5)

        response = client.delete(SCAN_URL, **_headers())

        assert response.status_code == 503
        assert response["Retry-After"] == "5"


def _put_token(client, token):
    return client.put(
        PUSH_TOKEN_URL,
        {"expo_push_token": token},
        content_type="application/json",
        **_headers(),
    )


class TestPushToken:
    @pytest.mark.parametrize(
        "token",
        [
            "ExponentPushToken[xxxxxxxxxxxxxxxxxxxxxx]",
            "ExpoPushToken[AbC-123_xyz]",
            "ExponentPushToken[" + "a" * 236 + "]",
        ],
    )
    def test_stores_an_expo_token(self, client, jobs, token):
        response = _put_token(client, token)

        assert response.status_code == 204
        jobs.register.assert_called_once_with(OWNER, token)

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "ExponentPushToken[]",
            "ExponentPushToken[a b]",
            "ExponentPushToken[a]]",
            "ExponentPushToken[a",
            "ExponentPushToken[a]\n",
            "FCMToken[a]",
            "ExponentPushToken[" + "a" * 237 + "]",
        ],
    )
    def test_refuses_anything_else(self, client, jobs, token):
        response = _put_token(client, token)

        assert response.status_code == 422
        jobs.register.assert_not_called()

    def test_forgets_the_token(self, client, jobs):
        response = client.delete(PUSH_TOKEN_URL, **_headers())

        assert response.status_code == 204
        jobs.forget.assert_called_once_with(OWNER)

    @pytest.mark.parametrize(
        "request_token",
        [
            lambda client: _put_token(client, "ExponentPushToken[a]"),
            lambda client: client.delete(PUSH_TOKEN_URL, **_headers()),
        ],
    )
    def test_try_again_later(self, client, jobs, request_token):
        jobs.register.side_effect = ScanUnavailableError("down", retry_after=5)
        jobs.forget.side_effect = ScanUnavailableError("down", retry_after=5)

        response = request_token(client)

        assert response.status_code == 503
        assert response["Retry-After"] == "5"


# On a real Redis, with the worker's task run in this process.


RECEIPT = ReceiptScan.model_validate(
    {
        "jp_shop_name": "サンプルマート",
        "en_shop_name": "Sample Mart",
        "receipt_date": "2026-05-30T12:34:56",
        "decimal_places": 0,
        "currency": "JPY",
        "items": [
            {
                "item_order": 1,
                "japanese_name": "おにぎり",
                "english_name": "Onigiri",
                "quantity": 2,
                "printed_price": 300,
            }
        ],
        "adjustments": [],
        "tax_lines": [{"rate": 10, "taxable_amount": None, "tax_amount": 30}],
        "amount_due": 330,
    }
)


HOSTED = HostedPhoto(url="https://res.cloudinary.com/r.jpg", public_id="r")


@pytest.fixture
def published():
    """Messages the routes publish, kept instead of sent to a broker."""
    with patch("receipts.scan_jobs._publish") as publish:
        yield publish


@pytest.fixture
def destroyed():
    """Photos queued for destruction, by the routes or by the worker."""
    destroy_later = MagicMock()
    with (
        patch("receipts.scan_jobs.destroy_later", destroy_later),
        patch("receipts.tasks.destroy_later", destroy_later),
    ):
        yield destroy_later


def _hosted_answer(content):
    response = requests.Response()
    response.status_code = 200
    response._content = content
    return response


@pytest.fixture
def model_and_hosts():
    """The OCR model and Cloudinary: an upload hosts the photo, a download
    returns it."""
    agent = MagicMock()
    agent.run = AsyncMock(return_value=SimpleNamespace(output=RECEIPT))
    with (
        patch("receipts.ocr.get_openrouter_receipt_agent", return_value=agent),
        patch(
            "receipts.image_hosting.cloudinary_upload_file", return_value=HOSTED
        ) as cloudinary,
        patch(
            "receipts.image_hosting.requests.get",
            return_value=_hosted_answer(b"jpeg-bytes"),
        ) as download,
    ):
        yield SimpleNamespace(agent=agent, cloudinary=cloudinary, download=download)


@contextmanager
def _delivered(task, **request):
    """Run ``task`` as a worker would for a message with this request."""
    task.push_request(**request)
    try:
        yield
    finally:
        task.pop_request()


def _run_worker(owner=OWNER, scan_id=SCAN_ID, task_id="task-1"):
    with (
        _delivered(process_scan, id=task_id, retries=0),
        patch.object(notify_scan, "delay") as notify,
    ):
        process_scan.run(owner, scan_id)
    return notify


@pytest.mark.redis
@pytest.mark.usefixtures("worker_loop")
class TestOnRedis:
    def test_a_scan_from_upload_to_pickup(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """An upload hosts the photo once, and Redis keeps only its reference.

        The phone's retry of the same upload hosts, stores and queues nothing
        new. The worker reads the hosted photo and uploads nothing, and its
        receipt is the synchronous route's for the same photo. Once picked up,
        the phone deletes the scan and the ID stays refused, but the photo
        stays hosted: it is the receipt's image.
        """
        accepted = _put(client)
        assert accepted.status_code == 202
        assert accepted.json() == _scan_body()
        published.assert_called_once_with(OWNER, SCAN_ID)
        model_and_hosts.cloudinary.assert_called_once_with(b"jpeg-bytes", "receipt.jpg")
        state = redis_db.hgetall(f"scan:{OWNER}:{SCAN_ID}")
        assert (state[b"photo_url"], state[b"photo_id"]) == (
            b"https://res.cloudinary.com/r.jpg",
            b"r",
        )
        assert redis_db.keys("scan:*") == [f"scan:{OWNER}:{SCAN_ID}".encode()]

        replay = _put(client)
        assert replay.status_code == 200
        assert replay.json() == _scan_body()
        published.assert_called_once()

        assert _put(client, data=b"other-bytes").status_code == 409
        model_and_hosts.cloudinary.assert_called_once()

        notify = _run_worker()
        notify.assert_called_once_with(OWNER, SCAN_ID)
        model_and_hosts.download.assert_called_once_with(
            "https://res.cloudinary.com/r.jpg", timeout=settings.UPSTREAM_HTTP_TIMEOUT
        )
        model_and_hosts.cloudinary.assert_called_once()

        ready = client.get(SCAN_URL, **_headers())
        assert ready.status_code == 200
        body = ready.json()
        assert (body["status"], body["captured_at"]) == ("ready", CAPTURED_AT)

        synchronous = client.post(
            "/api/v1/receipts/receipt-items/",
            {"file": _photo()},
            HTTP_AUTHORIZATION=f"Bearer {TOKEN}",
        )
        assert synchronous.status_code == 200
        assert body["receipt"] == synchronous.json()

        assert client.delete(SCAN_URL, **_headers()).status_code == 204
        assert client.get(SCAN_URL, **_headers()).status_code == 410
        assert _put(client).status_code == 410
        destroyed.assert_not_called()
        assert model_and_hosts.cloudinary.call_count == 2

    @pytest.mark.parametrize(
        "captured_at",
        [CAPTURED_AT, "2026-11-28T19:05:42+23:59", "2026-11-28T19:05:42-23:59"],
    )
    def test_an_undated_receipt_reads_back_dated_when_its_photo_was_taken(
        self, client, redis_db, published, model_and_hosts, captured_at
    ):
        """Any capture time the upload accepts dates the receipt, and reads back."""
        undated = RECEIPT.model_copy(update={"receipt_date": None})
        model_and_hosts.agent.run.return_value = SimpleNamespace(output=undated)
        assert _put(client, captured_at=captured_at).status_code == 202

        _run_worker()

        body = client.get(SCAN_URL, **_headers()).json()
        assert body["status"] == "ready"
        receipt_date = datetime.fromisoformat(body["receipt"]["receipt_date"])
        assert receipt_date == datetime.fromisoformat(captured_at)
        assert (
            receipt_date.utcoffset() == datetime.fromisoformat(captured_at).utcoffset()
        )

    def test_another_installation_cannot_see_the_scan(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """Deleting under another owner tombstones only that owner's ID."""
        assert _put(client).status_code == 202

        assert client.get(SCAN_URL, **_headers(OTHER_OWNER)).status_code == 404
        assert client.delete(SCAN_URL, **_headers(OTHER_OWNER)).status_code == 204
        assert client.get(SCAN_URL, **_headers()).status_code == 200
        destroyed.assert_not_called()

    def test_an_unknown_scan_is_not_found(self, client, redis_db):
        assert client.get(SCAN_URL, **_headers()).status_code == 404

    def test_a_deleted_id_hosts_nothing(self, client, redis_db, model_and_hosts):
        assert client.delete(SCAN_URL, **_headers()).status_code == 204

        assert _put(client).status_code == 410
        model_and_hosts.cloudinary.assert_not_called()

    def test_a_scan_deleted_before_it_is_read_has_its_photo_destroyed(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        assert _put(client).status_code == 202

        assert client.delete(SCAN_URL, **_headers()).status_code == 204

        destroyed.assert_called_once_with("r")
        notify = _run_worker()
        notify.assert_not_called()
        model_and_hosts.download.assert_not_called()

    def test_a_scan_deleted_while_it_is_read_is_never_finished(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """The delete destroys the photo; the worker's outcome is dropped."""
        assert _put(client).status_code == 202

        async def delete_during_the_read(prompt, deps):
            assert client.delete(SCAN_URL, **_headers()).status_code == 204
            return SimpleNamespace(output=RECEIPT)

        model_and_hosts.agent.run.side_effect = delete_during_the_read
        notify = _run_worker()

        notify.assert_not_called()
        assert client.get(SCAN_URL, **_headers()).status_code == 410
        destroyed.assert_called_once_with("r")

    @pytest.mark.parametrize(
        ("read", "status"),
        [
            (SimpleNamespace(output=RECEIPT), "ready"),
            (
                SimpleNamespace(output=RECEIPT.model_copy(update={"amount_due": 999})),
                "needs_review",
            ),
        ],
    )
    def test_a_finished_receipt_keeps_its_photo(
        self, client, redis_db, published, model_and_hosts, destroyed, read, status
    ):
        model_and_hosts.agent.run.return_value = read
        assert _put(client).status_code == 202

        _run_worker()

        assert client.get(SCAN_URL, **_headers()).json()["status"] == status
        assert client.delete(SCAN_URL, **_headers()).status_code == 204
        destroyed.assert_not_called()

    def test_a_scan_without_a_receipt_has_its_photo_destroyed(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """The worker destroys it when the scan ends, and the pickup's delete
        again, in case that run ended before its destroy: Cloudinary answers
        "not found" to the second."""
        model_and_hosts.agent.run.side_effect = UnexpectedModelBehavior("blurred")
        assert _put(client).status_code == 202

        _run_worker()

        assert client.get(SCAN_URL, **_headers()).json()["status"] == "unreadable"
        destroyed.assert_called_once_with("r")
        assert client.delete(SCAN_URL, **_headers()).status_code == 204
        assert destroyed.call_args_list == [call("r"), call("r")]

    @pytest.mark.parametrize("interruption", ["commit-replies-lost", "soft-limit"])
    def test_a_run_that_ended_after_its_commit_leaves_the_retry_to_finish(
        self, client, redis_db, published, model_and_hosts, destroyed, interruption
    ):
        """Redis applied the commit, but the run ended before the push and the
        destroy: every reply to the commit was lost, or the soft time limit
        struck. The retried message finds the scan finished and queues both."""
        model_and_hosts.agent.run.side_effect = UnexpectedModelBehavior("blurred")
        assert _put(client).status_code == 202
        commit = scan_store.commit

        def applied_but_lost(*args, **kwargs):
            commit(*args, **kwargs)
            raise redis.ConnectionError("reset")

        ending = (
            patch("receipts.tasks.scan_store.commit", side_effect=applied_but_lost)
            if interruption == "commit-replies-lost"
            else patch.object(notify_scan, "delay", side_effect=SoftTimeLimitExceeded)
        )
        with (
            _delivered(process_scan, id="task-1", retries=0),
            ending,
            patch("receipts.tasks.time.sleep"),
            patch.object(process_scan, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            process_scan.run(OWNER, SCAN_ID)

        assert retry.call_args.kwargs["countdown"] == 30
        assert client.get(SCAN_URL, **_headers()).json()["status"] == "unreadable"
        destroyed.assert_not_called()

        notify = _run_worker()

        notify.assert_called_once_with(OWNER, SCAN_ID)
        destroyed.assert_called_once_with("r")
        model_and_hosts.agent.run.assert_awaited_once()

    def test_a_delete_while_a_lost_commit_reply_is_tried_again_destroys_the_photo(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """The first commit applied but its reply was lost; the phone picked the
        result up and deleted the scan during the pause, so the commit tried
        again loses and the run queues nothing. The delete destroys it."""
        model_and_hosts.agent.run.side_effect = UnexpectedModelBehavior("blurred")
        assert _put(client).status_code == 202
        commit = scan_store.commit
        replies: list[bool] = []

        def first_reply_lost(*args, **kwargs):
            committed = commit(*args, **kwargs)
            if not replies:
                replies.append(committed)
                raise redis.ConnectionError("reset")
            return committed

        def phone_picks_up_and_deletes(pause):
            assert client.get(SCAN_URL, **_headers()).json()["status"] == "unreadable"
            assert client.delete(SCAN_URL, **_headers()).status_code == 204

        with (
            patch("receipts.tasks.scan_store.commit", side_effect=first_reply_lost),
            patch("receipts.tasks.time.sleep", side_effect=phone_picks_up_and_deletes),
        ):
            notify = _run_worker()

        notify.assert_not_called()
        destroyed.assert_called_once_with("r")

    @pytest.mark.parametrize("after_the_restart", ["re-read", "delete"])
    def test_a_scan_redis_rolled_back_never_destroys_its_photo(
        self,
        client,
        redis_db,
        published,
        model_and_hosts,
        destroyed,
        after_the_restart,
    ):
        """Redis came back from a snapshot taken before the scan finished.

        The phone already picked the receipt up and may have filed it to
        Settle Up with this photo as its image, so neither a re-read that ends
        without a receipt nor a delete that finds the scan unfinished destroys
        the photo.
        """
        key = f"scan:{OWNER}:{SCAN_ID}"
        assert _put(client).status_code == 202
        snapshot = redis_db.dump(key)
        _run_worker()
        picked_up = client.get(SCAN_URL, **_headers()).json()
        assert picked_up["receipt"]["receipt_image_url"] == HOSTED.url

        redis_db.restore(key, 0, snapshot, replace=True)
        redis_db.hset(key, "redis_run_id", "0" * 40)
        if after_the_restart == "re-read":
            model_and_hosts.agent.run.side_effect = UnexpectedModelBehavior("blurred")
            _run_worker()
            assert client.get(SCAN_URL, **_headers()).json()["status"] == "unreadable"
        assert client.delete(SCAN_URL, **_headers()).status_code == 204

        destroyed.assert_not_called()

    def test_a_photo_gone_from_its_host_fails_the_scan(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        assert _put(client).status_code == 202
        gone = _hosted_answer(b"")
        gone.status_code = 404
        model_and_hosts.download.return_value = gone

        _run_worker()

        assert client.get(SCAN_URL, **_headers()).json()["status"] == "failed"
        model_and_hosts.agent.run.assert_not_awaited()
        destroyed.assert_called_once_with("r")

    def test_a_stuck_scan_is_queued_again_by_a_status_check(
        self, client, redis_db, published, model_and_hosts
    ):
        """Its worker died and the message was lost: the deadline passes."""
        assert _put(client).status_code == 202
        assert scan_store.claim(OWNER, SCAN_ID, task_id="dead", fence="f")
        redis_db.hset(f"scan:{OWNER}:{SCAN_ID}", "deadline_ms", 1)

        response = client.get(SCAN_URL, **_headers())

        assert response.json()["status"] == "queued"
        assert published.call_count == 2

    def test_a_photo_host_that_fails_asks_the_phone_to_wait(
        self, client, redis_db, published, model_and_hosts
    ):
        """Nothing is stored, so the retry is a new upload."""
        model_and_hosts.cloudinary.side_effect = RuntimeError("Cloudinary is down")

        response = _put(client)

        assert response.status_code == 503
        assert response["Retry-After"] == "30"
        assert client.get(SCAN_URL, **_headers()).status_code == 404
        published.assert_not_called()

        model_and_hosts.cloudinary.side_effect = None
        assert _put(client).status_code == 202

    @override_settings(
        CLOUDINARY_CLOUD_NAME="cloud",
        CLOUDINARY_API_KEY="key",
        CLOUDINARY_API_SECRET="secret",
    )
    def test_a_photo_cloudinary_refuses_is_final_on_every_retry(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """The real SDK: Cloudinary answers 400 for a photo over the plan's
        size limit, so every upload of it is a 413, never a 503 to wait out."""
        model_and_hosts.cloudinary.side_effect = cloudinary_upload_file
        refusal = SimpleNamespace(
            status=400,
            data=b'{"error": {"message": "File size too large. Got 11534336. '
            b'Maximum is 10485760."}}',
            headers={},
        )

        with patch("cloudinary.uploader._http.request", return_value=refusal) as sdk:
            first = _put(client)
            again = _put(client)

        assert (first.status_code, again.status_code) == (413, 413)
        assert first.json() == {"detail": "The photo host refused this photo."}
        assert "Retry-After" not in first
        assert sdk.call_count == 2
        assert client.get(SCAN_URL, **_headers()).status_code == 404
        published.assert_not_called()
        destroyed.assert_not_called()

    def test_a_redis_that_refuses_writes_hosts_nothing(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """It still serves reads (a failed snapshot, a replica after a failover),
        so the upload fails before its photo is hosted: no retry leaves another
        photo on Cloudinary that nothing refers to."""
        redis_db.config_set("min-replicas-to-write", 1)
        try:
            responses = [_put(client) for _ in range(3)]
        finally:
            redis_db.config_set("min-replicas-to-write", 0)

        assert [r.status_code for r in responses] == [503, 503, 503]
        assert [r["Retry-After"] for r in responses] == ["5", "5", "5"]
        model_and_hosts.cloudinary.assert_not_called()
        published.assert_not_called()

        assert _put(client).status_code == 202
        model_and_hosts.cloudinary.assert_called_once()
        destroyed.assert_not_called()

    def test_an_upload_that_lost_the_race_destroys_its_photo(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        """A concurrent upload of the same photo stored the scan first: this
        one answers as a replay, and the photo it hosted is destroyed."""

        def concurrent_upload(photo, filename):
            first = scan_store.accept(
                OWNER,
                SCAN_ID,
                digest=hashlib.sha256(photo).hexdigest(),
                photo_url="https://res.cloudinary.com/first.jpg",
                photo_id="first",
                captured_at=CAPTURED_AT,
                captured_label=None,
            )
            assert first.created
            return HOSTED

        model_and_hosts.cloudinary.side_effect = concurrent_upload

        response = _put(client)

        assert response.status_code == 200
        assert response.json() == _scan_body()
        destroyed.assert_called_once_with("r")
        state = redis_db.hgetall(f"scan:{OWNER}:{SCAN_ID}")
        assert state[b"photo_id"] == b"first"

    def test_an_upload_deleted_while_hosting_destroys_its_photo(
        self, client, redis_db, published, model_and_hosts, destroyed
    ):
        def deleted_meanwhile(photo, filename):
            assert client.delete(SCAN_URL, **_headers()).status_code == 204
            return HOSTED

        model_and_hosts.cloudinary.side_effect = deleted_meanwhile

        assert _put(client).status_code == 410
        destroyed.assert_called_once_with("r")
        published.assert_not_called()

    def test_push_tokens(self, client, redis_db):
        assert _put_token(client, "ExponentPushToken[a]").status_code == 204
        assert redis_db.get(f"push-token:{OWNER}") == b"ExponentPushToken[a]"

        assert client.delete(PUSH_TOKEN_URL, **_headers()).status_code == 204
        assert redis_db.get(f"push-token:{OWNER}") is None
