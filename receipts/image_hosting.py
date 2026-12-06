"""Hosting for receipt photos: Cloudinary, falling back to catbox.moe.

Each host takes the photo's bytes and the file name it was uploaded with.

The synchronous scan hosts the photo after it was read, on Cloudinary or, if
that fails, on catbox.moe. A background scan's photo is hosted on Cloudinary
alone, when it is uploaded: a photo that never becomes a receipt is destroyed
again, and a catbox upload is public and cannot be. The worker downloads the
photo back from its URL.
"""

import logging
from dataclasses import dataclass

import cloudinary
import cloudinary.uploader
import requests
import urllib3
from cloudinary.exceptions import BadRequest
from django.conf import settings

logger = logging.getLogger(__name__)

CLOUDINARY_CONNECT_TIMEOUT = 5.0
"""Seconds each try to connect to Cloudinary may take.

The SDK leaves urllib3's retries on, which try a connection four times, POST
included, so an unreachable Cloudinary fails in about 20 s. Each read still
waits up to ``UPSTREAM_HTTP_TIMEOUT``.

The app sizes its limit on an upload from these values: the time to send the
photo at about 0.5 Mbps, plus 60 s for the answer (``uploadAnswerTime`` in its
``utils/scan-api.ts``), which is the four tries, one read of
``UPSTREAM_HTTP_TIMEOUT`` (30 s), 5 s for a Redis or broker call that times out
and 5 s for the answer to travel. The defaults use all of it, so raising this,
that timeout or the retries needs the app's value raised first: a phone that
gives up sooner never gets the 503 and its Retry-After, and sends the whole
photo again seconds later.
"""
PASSING_CLIENT_ERRORS = frozenset({408, 429})
"""The 4xx a photo host answers while it still has the photo: a timeout, a rate limit."""


class PhotoGoneError(Exception):
    """The host no longer has the photo: it answered with a 4xx that may not pass."""


class PhotoRefusedError(Exception):
    """Cloudinary refused the photo itself, so no retry of the same bytes can succeed.

    It answered 400: the photo is over the plan's size limit, or not an image
    it can read.
    """


@dataclass(frozen=True)
class HostedPhoto:
    """A photo on Cloudinary: its HTTPS URL, and the public ID that destroys it."""

    url: str
    public_id: str


def catbox_upload_file(data: bytes, filename: str) -> str:
    """Upload to catbox.moe and return the hosted file's URL."""
    response = requests.post(
        "https://catbox.moe/user/api.php",
        data={"reqtype": "fileupload"},
        files={"fileToUpload": (filename, data)},
        timeout=settings.UPSTREAM_HTTP_TIMEOUT,
    )
    response.raise_for_status()
    return response.text.strip()


def _cloudinary_timeout() -> urllib3.Timeout:
    """The timeout of a Cloudinary call, which the SDK hands to urllib3 as is."""
    return urllib3.Timeout(
        connect=CLOUDINARY_CONNECT_TIMEOUT, read=settings.UPSTREAM_HTTP_TIMEOUT
    )


def cloudinary_upload_file(data: bytes, filename: str) -> HostedPhoto:
    """Upload to Cloudinary and return the hosted file's HTTPS URL and public ID.

    The credentials go with each call instead of into the SDK's global config,
    so uploads running in parallel threads share no mutable state.

    Raises ``PhotoRefusedError`` when Cloudinary refuses the photo itself, and
    the SDK's own errors for anything that may pass.
    """
    try:
        upload_result = cloudinary.uploader.upload(
            data,
            filename=filename,
            cloud_name=settings.CLOUDINARY_CLOUD_NAME,
            api_key=settings.CLOUDINARY_API_KEY,
            api_secret=settings.CLOUDINARY_API_SECRET,
            timeout=_cloudinary_timeout(),
        )
    except BadRequest as error:
        raise PhotoRefusedError(str(error)) from error
    return HostedPhoto(
        url=upload_result["secure_url"], public_id=upload_result["public_id"]
    )


def cloudinary_destroy_file(public_id: str) -> None:
    """Delete a photo from Cloudinary, and its cached copies from the CDN.

    A photo that is already gone counts as destroyed: Cloudinary answers "not
    found" without an error. Raises ``cloudinary.exceptions.Error`` when
    Cloudinary cannot be reached or answers with an error.
    """
    cloudinary.uploader.destroy(
        public_id,
        invalidate=True,
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        timeout=_cloudinary_timeout(),
    )


def download_receipt_image(url: str) -> bytes:
    """The bytes of a hosted photo.

    Raises ``PhotoGoneError`` for a 4xx after which the photo will not come
    back, and what ``requests`` raises for a connection error, a timeout, a
    408, a 429 or a 5xx, which may pass.
    """
    response = requests.get(url, timeout=settings.UPSTREAM_HTTP_TIMEOUT)
    status = response.status_code
    if 400 <= status < 500 and status not in PASSING_CLIENT_ERRORS:
        raise PhotoGoneError(f"The photo host answered {status}")
    response.raise_for_status()
    return response.content


def upload_receipt_image(data: bytes, filename: str) -> str:
    """Host the receipt photo on Cloudinary, or on catbox.moe if that fails.

    Any Cloudinary failure (config, network, API error) falls back to catbox,
    and is logged with its traceback so the root cause is not lost. A catbox
    failure propagates: the photo could not be hosted anywhere.
    """
    try:
        return cloudinary_upload_file(data, filename).url
    except Exception:
        logger.warning(
            "Cloudinary upload failed; falling back to catbox", exc_info=True
        )
        return catbox_upload_file(data, filename)
