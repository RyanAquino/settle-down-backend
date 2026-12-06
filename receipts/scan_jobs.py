"""Background scans as the web service sees them: upload, status and discard.

An upload of a new scan ID hosts the photo on Cloudinary, then stores the scan
with the photo's reference and publishes its message. An upload under a known
ID is answered from Redis before anything is hosted: a retry with the same
photo replays the upload instead of creating a second scan. Until a new scan
is stored and published the answer is "try again later"
(``ScanUnavailableError``), unless Cloudinary refused the photo itself
(``PhotoRefusedError``), which no retry of it can change.

A status check or an upload replay also queues a stuck scan again (see
``receipts.scan_store.lookup``), which is how a scan recovers from a lost
message without any periodic job.

A photo that will never become a receipt is destroyed: one hosted for an
upload whose ID another request took first, and the photo of a scan deleted
without a receipt. A receipt's photo is its image, so a delete keeps it.

The app acts on "try again later" by route. One answered to an upload holds
back its uploads alone, and it sends the whole photo again the moment the wait
is over, so ``RETRY_AFTER_HOSTING`` and ``RETRY_AFTER_UNAVAILABLE`` are how
often it tries. One answered to a status check or a delete pauses every scan
request it makes, uploads included. So ``scan_status`` and ``discard_scan``
raise ``ScanUnavailableError`` only when Redis cannot serve the scan store,
never for the photo host: neither calls Cloudinary, and a destroy is only
queued, by ``destroy_later``, which never fails the request.
"""

import hashlib
import logging
from dataclasses import dataclass

import redis
from celery.exceptions import OperationalError

from receipts import image_hosting, scan_store
from receipts.image_hosting import HostedPhoto, PhotoRefusedError
from receipts.scan_store import Accepted, ScanRecord
from receipts.tasks import destroy_later, process_scan

logger = logging.getLogger(__name__)

RETRY_AFTER_HOSTING = 30
"""Seconds to wait after the photo host failed: every retry sends the photo again."""
RETRY_AFTER_UNAVAILABLE = 5
"""Seconds to wait after Redis or the broker failed."""

_RECEIPTS = frozenset({"ready", "needs_review"})
"""The statuses of a scan whose photo is a receipt's image, which is never destroyed."""


class ScanUnavailableError(Exception):
    """The scan store, the broker or the photo host cannot serve the request now."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Submitted:
    """A scan as its upload left it.

    ``created`` is False when the same photo was already uploaded under this
    ID.
    """

    record: ScanRecord
    created: bool


def _publish(owner: str, scan_id: str) -> None:
    """Queue a message that asks a worker to read the scan."""
    process_scan.apply_async(args=(owner, scan_id))


def submit_scan(
    owner: str,
    scan_id: str,
    *,
    photo: bytes,
    filename: str,
    captured_at: str,
    captured_label: str | None,
) -> Submitted:
    """Accept a scan upload, or replay one.

    Raises ``ScanDeletedError`` for a deleted scan, ``ScanConflictError`` for a
    different photo under a known ID, ``PhotoRefusedError`` for a photo the
    host refuses, and ``ScanUnavailableError`` when the photo host, Redis or
    the broker cannot be reached, other requests kept changing the scan
    (``ContendedError``), or the scan expired before its message was recorded
    (a ``KeyError`` from ``confirm``).
    """
    digest = hashlib.sha256(photo).hexdigest()
    try:
        accepted = scan_store.recognise(owner, scan_id, digest=digest)
        if accepted is None:
            accepted = _accept_new(
                owner,
                scan_id,
                hosted=_host(scan_id, photo, filename),
                digest=digest,
                captured_at=captured_at,
                captured_label=captured_label,
            )
        record = accepted.record
        if accepted.needs_message:
            _publish(owner, scan_id)
            record = scan_store.confirm(owner, scan_id)
    except (redis.RedisError, OperationalError, KeyError) as error:
        logger.exception("Could not accept scan %s", scan_id)
        raise ScanUnavailableError(
            "Scans cannot be accepted right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error
    return Submitted(record=record, created=accepted.created)


def _host(scan_id: str, photo: bytes, filename: str) -> HostedPhoto:
    """Host a new scan's photo on Cloudinary.

    Raises ``PhotoRefusedError`` when Cloudinary refuses the photo itself,
    which no retry can change, and ``ScanUnavailableError`` for any other
    failure, which may pass. No catbox fallback: a photo that never becomes a
    receipt is destroyed, and a catbox upload is public and permanent. The SDK
    blocks, which is fine in this synchronous view: Django runs it in a worker
    thread of its own.
    """
    try:
        return image_hosting.cloudinary_upload_file(photo, filename)
    except PhotoRefusedError as error:
        logger.warning("Cloudinary refused the photo of scan %s: %s", scan_id, error)
        raise
    except Exception as error:
        logger.exception("Could not host the photo of scan %s", scan_id)
        raise ScanUnavailableError(
            "The photo cannot be stored right now.", retry_after=RETRY_AFTER_HOSTING
        ) from error


def _accept_new(
    owner: str,
    scan_id: str,
    *,
    hosted: HostedPhoto,
    digest: str,
    captured_at: str,
    captured_label: str | None,
) -> Accepted:
    """Store a new scan with its hosted photo.

    Another request may have taken the ID since it was found new: a concurrent
    upload, or a delete. The answer is then the one that request left, and the
    photo just hosted is destroyed, since no scan refers to it. So is the
    photo of an accept that other requests kept from writing
    (``ContendedError``, which stores nothing), and the phone sends it again.
    """
    try:
        accepted = scan_store.accept(
            owner,
            scan_id,
            digest=digest,
            photo_url=hosted.url,
            photo_id=hosted.public_id,
            captured_at=captured_at,
            captured_label=captured_label,
        )
    except (
        scan_store.ScanConflictError,
        scan_store.ScanDeletedError,
        scan_store.ContendedError,
    ):
        destroy_later(hosted.public_id)
        raise
    if not accepted.created:
        destroy_later(hosted.public_id)
    return accepted


def scan_status(owner: str, scan_id: str) -> ScanRecord:
    """The scan, after queuing it again if it is stuck.

    A stuck scan whose message cannot be published is answered as it is: the
    next status check tries again. Raises ``KeyError`` for an unknown or
    expired scan, ``ScanDeletedError`` for a deleted one, and
    ``ScanUnavailableError`` when Redis cannot be reached, or other requests
    kept changing the scan while its message was recorded
    (``ContendedError``).
    """
    try:
        record, stuck = scan_store.lookup(owner, scan_id)
        if not stuck:
            return record
        try:
            _publish(owner, scan_id)
        except OperationalError:
            logger.exception("Could not queue stuck scan %s again", scan_id)
            return record
        logger.warning("Queued stuck scan %s again", scan_id)
        return scan_store.confirm(owner, scan_id)
    except redis.RedisError as error:
        logger.exception("Could not look scan %s up", scan_id)
        raise ScanUnavailableError(
            "Scans cannot be looked up right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error


def discard_scan(owner: str, scan_id: str) -> None:
    """Delete a scan, or tombstone an unknown one; raises ``ScanUnavailableError``.

    That error is a Redis that cannot be reached, or other requests that kept
    changing the scan while it was deleted (``ContendedError``).

    A scan without a receipt has its photo destroyed: one that had not
    finished, and one that ended ``unreadable`` or ``failed``, whose photo the
    worker destroyed already unless its run ended right after the commit
    (destroying it again changes nothing). A receipt's photo is kept, since it
    is the image the app files to Settle Up, and so is the photo of a scan an
    earlier Redis process stored, which the store gives no ``photo_id``: a
    restart may have rolled it back from finished.
    """
    try:
        discarded = scan_store.delete(owner, scan_id)
    except redis.RedisError as error:
        logger.exception("Could not delete scan %s", scan_id)
        raise ScanUnavailableError(
            "Scans cannot be deleted right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error
    if discarded.photo_id is not None and discarded.status not in _RECEIPTS:
        destroy_later(discarded.photo_id)


def register_push_token(owner: str, token: str) -> None:
    """Keep the owner's push token for 90 days; raises ``ScanUnavailableError``."""
    try:
        scan_store.set_push_token(owner, token)
    except redis.RedisError as error:
        logger.exception("Could not store a push token")
        raise ScanUnavailableError(
            "Push tokens cannot be stored right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error


def forget_push_token(owner: str) -> None:
    """Forget the owner's push token; raises ``ScanUnavailableError``."""
    try:
        scan_store.forget_push_token(owner)
    except redis.RedisError as error:
        logger.exception("Could not forget a push token")
        raise ScanUnavailableError(
            "Push tokens cannot be forgotten right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error
