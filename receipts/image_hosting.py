"""Hosting for receipt photos: Cloudinary, falling back to catbox.moe.

Each host takes the photo's bytes and the file name it was uploaded with, so
the synchronous scan (an upload in hand) and the background worker (bytes kept
in Redis) host a photo the same way.
"""

import logging

import cloudinary
import cloudinary.uploader
import requests
from django.conf import settings

logger = logging.getLogger(__name__)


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


def cloudinary_upload_file(data: bytes, filename: str) -> str:
    """Upload to Cloudinary and return the hosted file's HTTPS URL.

    The credentials go with each call instead of into the SDK's global config,
    so uploads running in parallel threads share no mutable state.
    """
    upload_result = cloudinary.uploader.upload(
        data,
        filename=filename,
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        timeout=settings.UPSTREAM_HTTP_TIMEOUT,
    )
    url: str = upload_result["secure_url"]
    return url


def upload_receipt_image(data: bytes, filename: str) -> str:
    """Host the receipt photo on Cloudinary, or on catbox.moe if that fails.

    A catbox failure propagates: the photo could not be hosted anywhere.
    """
    try:
        return cloudinary_upload_file(data, filename)
    except Exception:
        # Any Cloudinary failure (config, network, API error) falls back to
        # catbox; keep the traceback so the root cause is not lost.
        logger.warning(
            "Cloudinary upload failed; falling back to catbox", exc_info=True
        )
        return catbox_upload_file(data, filename)
