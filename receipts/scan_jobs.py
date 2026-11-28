"""Background scans as the web service sees them: upload, status and discard.

An upload is accepted only once Redis has it on disk: the scan is stored, its
message published, and ``WAITAOF`` confirms both, all on one connection. Until
then the answer is "try again later" (``ScanUnavailableError``), and a retry
with the same photo replays the upload instead of creating a second scan. A
Redis that cannot confirm writes on disk at all (no AOF) refuses the upload
before anything is stored.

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
    """The scan could not be stored or confirmed now; try again later."""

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


def _check_aof(connection: redis.Redis, scan_id: str) -> None:
    """Refuse an upload this Redis could never confirm on disk, before storing it.

    Without the check, a Redis running without AOF stored and published every
    upload and only then failed ``WAITAOF``: the worker read the scan and sent
    its push while every upload of it answered 503.
    """
    try:
        scan_store.check_aof(connection)
    except redis.ResponseError as error:
        logger.error(
            "Refused scan %s: Redis cannot confirm writes on disk (%s); "
            "it needs appendonly yes and Redis 7.2 or later",
            scan_id,
            error,
        )
        raise ScanUnavailableError(
            "Scans cannot be accepted right now.",
            retry_after=RETRY_AFTER_UNAVAILABLE,
        ) from error


def submit_scan(
    owner: str,
    scan_id: str,
    *,
    photo: bytes,
    filename: str,
    captured_at: str,
    captured_label: str | None = None,
) -> Submitted:
    """Accept a scan upload, or replay one, once it is safely on disk.

    Raises ``ScanDeletedError`` for a deleted scan, ``ScanConflictError`` for a
    different photo under a known ID, and ``ScanUnavailableError`` when the
    pending-bytes cap is reached, Redis or the broker cannot be reached, or the
    writes could not be confirmed on disk.
    """
    digest = hashlib.sha256(photo).hexdigest()
    try:
        with scan_store.pinned() as connection:
            _check_aof(connection, scan_id)
            accepted = scan_store.accept(
                connection,
                owner,
                scan_id,
                photo=photo,
                digest=digest,
                filename=filename,
                captured_at=captured_at,
                captured_label=captured_label,
            )
            if accepted.needs_message:
                _publish(owner, scan_id)
            record = scan_store.confirm(
                connection, owner, scan_id, published=accepted.needs_message
            )
            if not scan_store.wait_for_disk(connection):
                logger.error("Redis did not confirm scan %s on disk in time", scan_id)
                raise ScanUnavailableError(
                    "The scan could not be confirmed on disk.",
                    retry_after=RETRY_AFTER_UNAVAILABLE,
                )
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
        with scan_store.pinned() as connection:
            record, stuck = scan_store.lookup(connection, owner, scan_id)
            if not stuck:
                return record
            try:
                _publish(owner, scan_id)
            except OperationalError:
                # The next status check tries again.
                logger.exception("Could not queue stuck scan %s again", scan_id)
                return record
            logger.warning("Queued stuck scan %s again", scan_id)
            return scan_store.confirm(connection, owner, scan_id, published=True)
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
