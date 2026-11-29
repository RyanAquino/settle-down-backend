"""Background scans as the web service sees them: upload, status and discard.

An upload is accepted once the scan is stored and its message published.
Until then the answer is "try again later" (``ScanUnavailableError``), and a
retry with the same photo replays the upload instead of creating a second
scan.

A status check or an upload replay also queues a stuck scan again (see
``receipts.scan_store.lookup``), which is how a scan recovers from a lost
message without any periodic job.
"""

import hashlib
import logging
from dataclasses import dataclass

import redis
from celery.exceptions import OperationalError

from receipts import scan_store
from receipts.scan_store import ScanRecord
from receipts.tasks import process_scan

logger = logging.getLogger(__name__)

# Seconds a phone should wait before trying again.
RETRY_AFTER_FULL = 30
RETRY_AFTER_UNAVAILABLE = 5


class ScanUnavailableError(Exception):
    """The scan store or the broker cannot serve the request now; try again later."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Submitted:
    record: ScanRecord
    # False when the same photo was already uploaded under this ID.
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
    captured_label: str | None = None,
) -> Submitted:
    """Accept a scan upload, or replay one.

    Raises ``ScanDeletedError`` for a deleted scan, ``ScanConflictError`` for a
    different photo under a known ID, and ``ScanUnavailableError`` when the
    pending-bytes cap is reached or Redis or the broker cannot be reached.
    """
    digest = hashlib.sha256(photo).hexdigest()
    try:
        accepted = scan_store.accept(
            owner,
            scan_id,
            photo=photo,
            digest=digest,
            filename=filename,
            captured_at=captured_at,
            captured_label=captured_label,
        )
        record = accepted.record
        if accepted.needs_message:
            _publish(owner, scan_id)
            record = scan_store.confirm(owner, scan_id)
    except scan_store.ScanStoreFullError as error:
        logger.warning("Refused scan %s: the pending-bytes cap is reached", scan_id)
        raise ScanUnavailableError(
            "Too many photos are waiting to be read.", retry_after=RETRY_AFTER_FULL
        ) from error
    except (redis.RedisError, OperationalError, KeyError) as error:
        # KeyError: the scan expired between the accept and its confirmation.
        logger.exception("Could not accept scan %s", scan_id)
        raise ScanUnavailableError(
            "Scans cannot be accepted right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error
    return Submitted(record=record, created=accepted.created)


def scan_status(owner: str, scan_id: str) -> ScanRecord:
    """The scan, after queuing it again if it is stuck.

    Raises ``KeyError`` for an unknown or expired scan, ``ScanDeletedError``
    for a deleted one, and ``ScanUnavailableError`` when Redis cannot be
    reached.
    """
    try:
        record, stuck = scan_store.lookup(owner, scan_id)
        if not stuck:
            return record
        try:
            _publish(owner, scan_id)
        except OperationalError:
            # The next status check tries again.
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
    """Delete a scan, or tombstone an unknown one; raises ``ScanUnavailableError``."""
    try:
        scan_store.delete(owner, scan_id)
    except redis.RedisError as error:
        logger.exception("Could not delete scan %s", scan_id)
        raise ScanUnavailableError(
            "Scans cannot be deleted right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error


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
