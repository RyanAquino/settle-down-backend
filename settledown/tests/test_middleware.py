"""Form and multipart bodies on PUT, parsed only when a route reads them.

Through Django's test ``Client`` (the URL conf, the middleware stack, bearer
auth) on the real routes, with the scan store mocked, plus the async path of
the middleware called directly.
"""

import asyncio
from typing import cast
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.client import encode_multipart

from receipts.scan_jobs import Submitted
from receipts.scan_store import ScanRecord
from settledown.middleware import GetResponseAsync, put_form_bodies

TOKEN = "test-app-token"
OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
SCAN_URL = "/api/v1/receipts/scans/0f8fad5b-d9cb-469f-a165-70867728950e"
PUSH_TOKEN_URL = "/api/v1/receipts/push-token"
AUTH = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
OWNER_HEADER = {"HTTP_X_INSTALLATION_ID": OWNER}
MULTIPART = "multipart/form-data; boundary=BoUnDaRy"


@pytest.fixture(autouse=True)
def _app_token():
    with override_settings(APP_AUTH=TOKEN):
        yield


def _multipart(**fields):
    return encode_multipart("BoUnDaRy", fields)


class TestThroughTheRoutes:
    def test_a_multipart_body_sent_to_a_json_route_is_a_bad_request(self, client):
        """Parsed up front, it consumed the body the JSON route then read: a 500."""
        with patch("receipts.api.register_push_token") as register:
            response = client.put(
                PUSH_TOKEN_URL,
                _multipart(expo_push_token="ExponentPushToken[a]"),
                content_type=MULTIPART,
                **AUTH,
                **OWNER_HEADER,
            )

        assert response.status_code == 400
        assert response.json()["detail"].startswith("Cannot parse request body")
        register.assert_not_called()

    def test_a_json_body_on_a_json_route_is_read_as_before(self, client):
        with patch("receipts.api.register_push_token") as register:
            response = client.put(
                PUSH_TOKEN_URL,
                {"expo_push_token": "ExponentPushToken[a]"},
                content_type="application/json",
                **AUTH,
                **OWNER_HEADER,
            )

        assert response.status_code == 204
        register.assert_called_once_with(OWNER, "ExponentPushToken[a]")

    def test_a_route_that_takes_a_file_reads_it_from_a_put(self, client):
        with patch("receipts.api.submit_scan") as submit:
            submit.return_value = Submitted(
                record=ScanRecord("queued", "2026-11-28T19:05:42+09:00", None),
                created=True,
            )
            response = client.put(
                SCAN_URL,
                _multipart(
                    file=SimpleUploadedFile("receipt.jpg", b"jpeg-bytes"),
                    captured_at="2026-11-28T19:05:42+09:00",
                ),
                content_type=MULTIPART,
                **AUTH,
                **OWNER_HEADER,
            )

        assert response.status_code == 202
        assert submit.call_args.kwargs["photo"] == b"jpeg-bytes"

    def test_an_upload_is_not_read_before_the_bearer_check(self, client):
        """A body that cannot be parsed shows it: the answer is still a 401."""
        response = client.put(
            SCAN_URL, b"not multipart", content_type="multipart/form-data"
        )

        assert response.status_code == 401

    @pytest.mark.parametrize(
        ("method", "url"),
        [("put", SCAN_URL), ("post", "/api/v1/receipts/receipt-items/")],
    )
    def test_a_multipart_body_that_cannot_be_parsed_is_a_bad_request(
        self, client, method, url
    ):
        """No boundary: a 500 with a traceback, or Django's HTML 400 page."""
        with (
            patch("receipts.api.submit_scan") as submit,
            patch("receipts.api.scan_receipt") as scan_receipt,
        ):
            response = getattr(client, method)(
                url,
                b"not multipart",
                content_type="multipart/form-data",
                **AUTH,
                **OWNER_HEADER,
            )

        assert response.status_code == 400
        assert response["Content-Type"] == "application/json; charset=utf-8"
        assert response.json() == {"detail": "Cannot parse request body"}
        submit.assert_not_called()
        scan_receipt.assert_not_called()


def _put_request():
    return RequestFactory().put(
        "/anywhere",
        _multipart(
            file=SimpleUploadedFile("receipt.jpg", b"jpeg-bytes"),
            captured_at="2026-11-28T19:05:42+09:00",
        ),
        content_type=MULTIPART,
    )


class TestMiddleware:
    @pytest.mark.parametrize("mode", ["sync", "async"])
    def test_a_put_body_is_parsed_when_it_is_first_read(self, mode):
        seen = {}

        def read(request):
            seen["parsed_before"] = hasattr(request, "_files")
            seen["file"] = request.FILES["file"].read()
            seen["captured_at"] = request.POST["captured_at"]
            seen["method"] = request.method
            return HttpResponse()

        async def read_async(request):
            return read(request)

        if mode == "sync":
            put_form_bodies(read)(_put_request())
        else:
            middleware = cast(GetResponseAsync, put_form_bodies(read_async))
            asyncio.run(middleware(_put_request()))

        assert seen == {
            "parsed_before": False,
            "file": b"jpeg-bytes",
            "captured_at": "2026-11-28T19:05:42+09:00",
            "method": "PUT",
        }

    def test_other_methods_are_left_as_django_parses_them(self):
        request = RequestFactory().patch(
            "/anywhere", _multipart(field="value"), content_type=MULTIPART
        )

        put_form_bodies(lambda request: HttpResponse())(request)

        assert request.POST == {}
        assert request.FILES == {}
