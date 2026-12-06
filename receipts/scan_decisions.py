"""What the scan store answers, apart from Redis.

``receipts.scan_store`` keeps background scans and push tokens in Redis, and
its calls answer with the types here. Callers import them from ``scan_store``,
which re-exports them. This module imports nothing that talks to Redis, Django
or a network, so what it holds can be read and tested on its own.
"""

from dataclasses import dataclass
from typing import Literal, get_args

ScanStatus = Literal[
    "queued", "processing", "ready", "needs_review", "unreadable", "failed"
]
SCAN_STATUSES: tuple[ScanStatus, ...] = (
    "queued",
    "processing",
    "ready",
    "needs_review",
    "unreadable",
    "failed",
)
FinishedStatus = Literal["ready", "needs_review", "unreadable", "failed"]
FINISHED_STATUSES: tuple[FinishedStatus, ...] = get_args(FinishedStatus)


class ScanDeletedError(Exception):
    """The scan was deleted: its ID stays refused until the tombstone expires."""


class ScanConflictError(Exception):
    """A different photo was already uploaded under this scan ID."""


@dataclass(frozen=True)
class ScanRecord:
    """A scan's status, capture time and receipt.

    ``receipt_json`` is the receipt as JSON, once the scan is ready or needs
    review.
    """

    status: ScanStatus
    captured_at: str
    receipt_json: str | None


@dataclass(frozen=True)
class Accepted:
    """An upload under a scan ID, as the scan store answers it.

    ``created`` is False when this photo was already uploaded under this ID (a
    replay), and ``needs_message`` is True when the scan needs a new message:
    new, or stuck (see ``lookup``).
    """

    record: ScanRecord
    created: bool
    needs_message: bool


@dataclass(frozen=True)
class Held:
    """This message's own task holds the scan, and its claim has not ended.

    A delivery of the same message still waits for a worker child or reads the
    scan, or died while reading it; the claim's deadline settles which.
    ``seconds_left`` counts the whole seconds until that deadline.
    """

    seconds_left: int


@dataclass(frozen=True)
class Claim:
    """A scan taken for reading under ``fence``.

    ``attempts`` counts the times the scan was claimed, this claim included.
    ``photo_url`` is where the upload hosted its photo, and ``photo_id`` the
    photo's Cloudinary public ID, to destroy if the scan ends without a
    receipt. It is None when an earlier Redis process stored the scan: a
    restart may have rolled a finished scan back, so its photo is kept.
    """

    fence: str
    attempts: int
    photo_url: str
    photo_id: str | None
    captured_at: str


@dataclass(frozen=True)
class AlreadyFinished:
    """A scan an earlier run already finished, as a later message finds it.

    That run may have ended between its commit and what it queues next (every
    reply to the commit lost, or the soft time limit), so its push, and for a
    scan without a receipt the destroy of ``photo_id``, may still be due.
    ``photo_id`` is None for a receipt's photo, and for a scan an earlier Redis
    process stored.
    """

    status: FinishedStatus
    photo_id: str | None


@dataclass(frozen=True)
class Discarded:
    """A scan as ``delete`` found it.

    ``status`` is None for an unknown or expired scan, and ``deleted`` for one
    deleted already; ``photo_id`` is its photo's Cloudinary public ID, if it
    had one and the running Redis process stored the scan.
    """

    status: str | None
    photo_id: str | None


@dataclass(frozen=True)
class FinishedScan:
    """A finished scan as ``claim_push`` hands it to its push.

    ``captured_label`` is the capture time as the phone shows it, when it sent
    one with the photo.
    """

    status: FinishedStatus
    captured_at: str
    receipt_json: str | None
    captured_label: str | None = None


@dataclass(frozen=True)
class PushHeld:
    """Another run holds the scan's push, and its claim has not ended.

    That run is sending the push, or it ended without saying what came of it:
    it died, or its last scan store call failed. The claim's deadline settles
    which. ``seconds_left`` counts the whole seconds until that deadline.
    """

    seconds_left: int
