"""Receipt-image hosting: Cloudinary (primary) and catbox.moe (fallback).

Also the background scan's side of Cloudinary: downloading a hosted photo for
the worker, and destroying one that never became a receipt.
"""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import cloudinary.uploader
import pytest
import requests
import urllib3
from cloudinary.exceptions import (
    AuthorizationRequired,
    BadRequest,
    GeneralError,
    NotAllowed,
    RateLimited,
)
from cloudinary.exceptions import Error as CloudinaryError
from django.conf import settings
from django.test import override_settings

from receipts.image_hosting import (
    CLOUDINARY_CONNECT_TIMEOUT,
    HostedPhoto,
    PhotoGoneError,
    PhotoRefusedError,
    catbox_upload_file,
    cloudinary_destroy_file,
    cloudinary_upload_file,
    download_receipt_image,
    upload_receipt_image,
)

CREDENTIALS = override_settings(
    CLOUDINARY_CLOUD_NAME="cloud",
    CLOUDINARY_API_KEY="key",
    CLOUDINARY_API_SECRET="secret",
)
SDK_REQUEST = cloudinary.uploader._http.request
"""The SDK's real HTTP call, kept before the conftest stops every test reaching it."""


def _assert_split_timeout(timeout):
    """A connection to Cloudinary waits 5 s, and each read the upstream timeout."""
    assert isinstance(timeout, urllib3.Timeout)
    assert timeout.connect_timeout == CLOUDINARY_CONNECT_TIMEOUT == 5
    assert timeout.read_timeout == settings.UPSTREAM_HTTP_TIMEOUT


def test_catbox_upload_posts_the_bytes_under_their_name_and_returns_the_url():
    with patch("receipts.image_hosting.requests.post") as post:
        post.return_value.text = "https://files.catbox.moe/abc.jpg\n"
        url = catbox_upload_file(b"jpeg-bytes", "receipt.jpg")

    assert url == "https://files.catbox.moe/abc.jpg"
    (endpoint,) = post.call_args.args
    assert endpoint == "https://catbox.moe/user/api.php"
    assert post.call_args.kwargs["data"] == {"reqtype": "fileupload"}
    assert post.call_args.kwargs["timeout"] == settings.UPSTREAM_HTTP_TIMEOUT
    assert post.call_args.kwargs["files"] == {
        "fileToUpload": ("receipt.jpg", b"jpeg-bytes")
    }


def test_a_catbox_error_page_is_never_returned_as_the_url():
    with patch("receipts.image_hosting.requests.post") as post:
        post.return_value.text = "412 Precondition Failed"
        post.return_value.raise_for_status.side_effect = requests.HTTPError("412")

        with pytest.raises(requests.HTTPError):
            catbox_upload_file(b"jpeg-bytes", "receipt.jpg")


@CREDENTIALS
def test_cloudinary_upload_signs_each_call_and_returns_the_https_url_and_id():
    with (
        patch("receipts.image_hosting.cloudinary.config") as config,
        patch("receipts.image_hosting.cloudinary.uploader.upload") as cloud_upload,
    ):
        cloud_upload.return_value = {
            "secure_url": "https://res.cloudinary.com/r.jpg",
            "url": "http://res.cloudinary.com/r.jpg",
            "public_id": "r",
        }
        hosted = cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg")

    assert hosted == HostedPhoto(url="https://res.cloudinary.com/r.jpg", public_id="r")
    config.assert_not_called()
    assert cloud_upload.call_args.args == (b"jpeg-bytes",)
    kwargs = dict(cloud_upload.call_args.kwargs)
    _assert_split_timeout(kwargs.pop("timeout"))
    assert kwargs == {
        "filename": "receipt.jpg",
        "cloud_name": "cloud",
        "api_key": "key",
        "api_secret": "secret",
    }


@CREDENTIALS
def test_cloudinary_sends_raw_bytes_as_a_file_part_named_after_the_upload():
    """The real SDK takes the bytes and names the multipart file ``filename``."""
    with (
        patch(
            "cloudinary.uploader._http.request",
            side_effect=RuntimeError("stopped before the network"),
        ) as request,
        pytest.raises(RuntimeError, match="stopped before the network"),
    ):
        cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg")

    fields = request.call_args.kwargs["fields"]
    assert ("file", ("receipt.jpg", b"jpeg-bytes")) in fields
    assert "filename" not in {key for key, _ in fields}


def _cloudinary_answer(status, body):
    return SimpleNamespace(status=status, data=body, headers={})


@CREDENTIALS
@pytest.mark.parametrize(
    "message",
    [
        "File size too large. Got 11534336. Maximum is 10485760.",
        "Invalid image file",
    ],
)
def test_a_photo_cloudinary_refuses_is_refused_for_good(message):
    """A 400 is about the photo itself: over the plan's size limit, or not an
    image Cloudinary can read. The same bytes are refused on every retry."""
    body = f'{{"error": {{"message": "{message}"}}}}'.encode()
    with (
        patch(
            "cloudinary.uploader._http.request",
            return_value=_cloudinary_answer(400, body),
        ),
        pytest.raises(PhotoRefusedError, match=message) as raised,
    ):
        cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg")

    assert isinstance(raised.value.__cause__, BadRequest)


@CREDENTIALS
@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, AuthorizationRequired),
        (403, NotAllowed),
        (420, RateLimited),
        (429, RateLimited),
        (500, GeneralError),
        (503, GeneralError),
    ],
)
def test_a_cloudinary_failure_that_may_pass_keeps_the_sdk_error(status, error):
    """Credentials, the account, a rate limit or an outage: nothing about the
    photo, so a later retry of the same bytes may succeed."""
    with (
        patch(
            "cloudinary.uploader._http.request",
            return_value=_cloudinary_answer(status, b'{"error": {"message": "no"}}'),
        ),
        pytest.raises(error) as raised,
    ):
        cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg")

    assert not isinstance(raised.value, PhotoRefusedError)


def test_a_photo_cloudinary_refuses_is_hosted_on_catbox_by_a_synchronous_scan():
    with (
        patch(
            "receipts.image_hosting.cloudinary_upload_file",
            side_effect=PhotoRefusedError("File size too large"),
        ),
        patch(
            "receipts.image_hosting.catbox_upload_file",
            return_value="https://files.catbox.moe/abc.jpg",
        ) as catbox,
    ):
        url = upload_receipt_image(b"jpeg-bytes", "receipt.jpg")

    assert url == "https://files.catbox.moe/abc.jpg"
    catbox.assert_called_once_with(b"jpeg-bytes", "receipt.jpg")


@CREDENTIALS
@pytest.mark.parametrize(
    "call",
    [
        lambda: cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg"),
        lambda: cloudinary_destroy_file("r"),
    ],
    ids=["upload", "destroy"],
)
def test_an_unreachable_cloudinary_fails_well_within_the_apps_upload_timeout(call):
    """urllib3 tries a connection four times, POST included, and each try waits
    for the connect timeout alone: about 20 s in all, inside the 60 s the app
    leaves an upload's answer once the photo is sent, so the phone gets the 503
    and its Retry-After."""
    attempts = []

    def unreachable(address, timeout, *args, **kwargs):
        attempts.append((address, timeout))
        raise TimeoutError("timed out")

    with (
        patch("cloudinary.uploader._http.request", SDK_REQUEST),
        patch("urllib3.util.connection.create_connection", side_effect=unreachable),
        pytest.raises(CloudinaryError, match="ConnectTimeoutError"),
    ):
        call()

    assert [address for address, _ in attempts] == [("api.cloudinary.com", 443)] * 4
    assert sum(timeout for _, timeout in attempts) <= 20


def test_both_hosts_failing_raises_the_catbox_error(caplog):
    with (
        patch(
            "receipts.image_hosting.cloudinary_upload_file",
            side_effect=RuntimeError("cloudinary down"),
        ),
        patch(
            "receipts.image_hosting.catbox_upload_file",
            side_effect=requests.ConnectionError("catbox down"),
        ) as catbox,
        caplog.at_level(logging.WARNING, logger="receipts.image_hosting"),
        pytest.raises(requests.ConnectionError, match="catbox down"),
    ):
        upload_receipt_image(b"jpeg-bytes", "receipt.jpg")

    catbox.assert_called_once_with(b"jpeg-bytes", "receipt.jpg")
    (record,) = caplog.records
    assert record.exc_info[1].args == ("cloudinary down",)


def test_the_fallback_answers_with_the_cloudinary_url():
    with patch(
        "receipts.image_hosting.cloudinary_upload_file",
        return_value=HostedPhoto(url="https://res.cloudinary.com/r.jpg", public_id="r"),
    ):
        assert (
            upload_receipt_image(b"jpeg-bytes", "receipt.jpg")
            == "https://res.cloudinary.com/r.jpg"
        )


@CREDENTIALS
def test_a_destroy_signs_each_call_and_clears_the_cdn_copy():
    with (
        patch("receipts.image_hosting.cloudinary.config") as config,
        patch("receipts.image_hosting.cloudinary.uploader.destroy") as destroy,
    ):
        destroy.return_value = {"result": "ok"}
        cloudinary_destroy_file("r")

    config.assert_not_called()
    kwargs = dict(destroy.call_args.kwargs)
    _assert_split_timeout(kwargs.pop("timeout"))
    assert destroy.call_args.args == ("r",)
    assert kwargs == {
        "invalidate": True,
        "cloud_name": "cloud",
        "api_key": "key",
        "api_secret": "secret",
    }


@CREDENTIALS
@pytest.mark.parametrize("result", [b'{"result": "ok"}', b'{"result": "not found"}'])
def test_the_sdk_sends_a_destroy_that_invalidates_the_cdn(result):
    """A photo already gone is no error: destroying it again changes nothing."""
    with patch(
        "cloudinary.uploader._http.request",
        return_value=_cloudinary_answer(200, result),
    ) as request:
        cloudinary_destroy_file("r")

    kwargs = request.call_args.kwargs
    assert kwargs["url"] == "https://api.cloudinary.com/v1_1/cloud/image/destroy"
    _assert_split_timeout(kwargs["timeout"])
    fields = dict(kwargs["fields"])
    assert (fields["public_id"], fields["invalidate"], fields["api_key"]) == (
        "r",
        "1",
        "key",
    )
    assert "signature" in fields


@CREDENTIALS
def test_a_destroy_cloudinary_refuses_raises_its_error():
    with (
        patch(
            "cloudinary.uploader._http.request",
            return_value=_cloudinary_answer(500, b'{"error": {"message": "down"}}'),
        ),
        pytest.raises(CloudinaryError, match="down"),
    ):
        cloudinary_destroy_file("r")


def _download_answer(status_code, content=b""):
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response.url = "https://res.cloudinary.com/r.jpg"
    return response


def test_a_download_returns_the_hosted_bytes():
    with patch(
        "receipts.image_hosting.requests.get",
        return_value=_download_answer(200, b"jpeg-bytes"),
    ) as get:
        photo = download_receipt_image("https://res.cloudinary.com/r.jpg")

    assert photo == b"jpeg-bytes"
    get.assert_called_once_with(
        "https://res.cloudinary.com/r.jpg", timeout=settings.UPSTREAM_HTTP_TIMEOUT
    )


@pytest.mark.parametrize("status_code", [400, 403, 404, 410, 499])
def test_a_photo_the_host_no_longer_has_is_gone(status_code):
    with (
        patch(
            "receipts.image_hosting.requests.get",
            return_value=_download_answer(status_code),
        ),
        pytest.raises(PhotoGoneError, match=str(status_code)),
    ):
        download_receipt_image("https://res.cloudinary.com/r.jpg")


@pytest.mark.parametrize("status_code", [408, 429, 500, 502, 503])
def test_a_host_error_may_pass(status_code):
    """A timeout, a rate limit or a server error: the photo is still there."""
    with (
        patch(
            "receipts.image_hosting.requests.get",
            return_value=_download_answer(status_code),
        ),
        pytest.raises(requests.HTTPError),
    ):
        download_receipt_image("https://res.cloudinary.com/r.jpg")
