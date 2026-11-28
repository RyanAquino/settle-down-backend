"""Receipt-image hosting: Cloudinary (primary) and catbox.moe (fallback)."""

import logging
from unittest.mock import patch

import pytest
import requests
from django.conf import settings
from django.test import override_settings

from receipts.image_hosting import (
    catbox_upload_file,
    cloudinary_upload_file,
    upload_receipt_image,
)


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


@override_settings(
    CLOUDINARY_CLOUD_NAME="cloud",
    CLOUDINARY_API_KEY="key",
    CLOUDINARY_API_SECRET="secret",
)
def test_cloudinary_upload_signs_each_call_and_returns_the_https_url():
    with (
        patch("receipts.image_hosting.cloudinary.config") as config,
        patch("receipts.image_hosting.cloudinary.uploader.upload") as cloud_upload,
    ):
        cloud_upload.return_value = {
            "secure_url": "https://res.cloudinary.com/r.jpg",
            "url": "http://res.cloudinary.com/r.jpg",
        }
        url = cloudinary_upload_file(b"jpeg-bytes", "receipt.jpg")

    assert url == "https://res.cloudinary.com/r.jpg"
    config.assert_not_called()
    assert cloud_upload.call_args.args == (b"jpeg-bytes",)
    assert cloud_upload.call_args.kwargs == {
        "filename": "receipt.jpg",
        "cloud_name": "cloud",
        "api_key": "key",
        "api_secret": "secret",
        "timeout": settings.UPSTREAM_HTTP_TIMEOUT,
    }


@override_settings(
    CLOUDINARY_CLOUD_NAME="cloud",
    CLOUDINARY_API_KEY="key",
    CLOUDINARY_API_SECRET="secret",
)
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
