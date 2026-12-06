"""What the scan store answers and decides, apart from Redis.

``receipts.scan_store`` keeps background scans and push tokens in Redis, and
its calls answer with the types here. Callers import them from ``scan_store``,
which re-exports them. This module imports nothing that talks to Redis, Django
or a network, so what it holds can be read and tested on its own.

A call that changes a key runs as one transaction (``scan_store._transact``):
it watches the key, reads it, decides here, and writes what was decided only
if the key did not change since the read. A decision is a pure function from
what was read (a ``Scan``, or a push token) and the call's arguments to a
``Decided``: the call's answer and the ``Writes`` that go with it, or none.
Nothing a decision does can reach Redis while the key is watched.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeIs, get_args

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


@dataclass(frozen=True)
class Scan:
    """A scan as a call reads it: its hash, and Redis's clock.

    ``fields`` is empty for an unknown or expired scan. ``now_ms`` is Redis's
    ``TIME`` in milliseconds, read by the same transaction, so the web
    service and the worker never compare clocks.
    """

    fields: Mapping[str, str]
    now_ms: int


@dataclass(frozen=True)
class ServedScan(Scan):
    """A scan, with the run ID of the Redis process that serves the call.

    Only a scan whose ``redis_run_id`` is this one may name its photo for
    destruction (see ``Claim``). It is a str, never None, so a scan stored
    with no run ID never matches.
    """

    run_id: str


@dataclass(frozen=True)
class Writes:
    """What a call writes to its key, applied in this order.

    ``DEL`` the key when ``drop``, ``HSET`` the fields of ``put``, ``HDEL`` the
    fields in ``remove``, then ``PEXPIRE`` the key to ``expire_ms``.
    """

    drop: bool = False
    put: Mapping[str, str | int] = field(default_factory=dict)
    remove: tuple[str, ...] = ()
    expire_ms: int | None = None


@dataclass(frozen=True)
class Decided[Answer]:
    """A call's answer, and what it writes; ``writes`` is None for nothing."""

    answer: Answer
    writes: Writes | None = None


def forget_token(stored: str | None, token: str) -> Decided[None]:
    """Forget the stored push token only while it is ``token``.

    ``token`` is one Expo said is no longer valid. A token the phone
    registered since is another one, and is kept.
    """
    return Decided(None, Writes(drop=True) if stored == token else None)


def _finished(status: str | None) -> TypeIs[FinishedStatus]:
    """Whether ``status`` is one a scan ends with."""
    return status in FINISHED_STATUSES


def _required(fields: Mapping[str, str], name: str) -> str:
    """A field every accepted scan has.

    A hash without it was written by nothing in this module, so it is a
    ``ValueError``: never a ``KeyError``, which the scan store's callers read
    as an unknown scan.
    """
    if name not in fields:
        raise ValueError(f"The scan has no {name}")
    return fields[name]


def _seconds_until(deadline_ms: int, now_ms: int) -> int:
    """The whole seconds from ``now_ms`` until ``deadline_ms``, rounded up."""
    return math.ceil((deadline_ms - now_ms) / 1000)


def claim_push(
    scan: Scan, *, fence: str, hold_ms: int
) -> Decided[FinishedScan | PushHeld | None]:
    """Hand a finished scan's push to the run with ``fence`` for ``hold_ms``.

    None when there is no push to send: the scan is unknown, a reservation,
    deleted or still going, or its push was recorded (``pushed_ms``, present
    even when empty). ``PushHeld`` while another fence's claim has not reached
    its deadline. Otherwise the claim is this fence's, new, taken back from a
    claim past its deadline, or renewed: the same fence claiming again (its
    reply was lost) is handed the scan again, and its deadline starts again.
    """
    fields = scan.fields
    status = fields.get("status")
    if "pushed_ms" in fields or not _finished(status):
        return Decided(None)
    deadline = fields.get("push_deadline_ms")
    if (
        fields.get("push_fence") != fence
        and deadline is not None
        and scan.now_ms < int(deadline)
    ):
        return Decided(
            PushHeld(seconds_left=_seconds_until(int(deadline), scan.now_ms))
        )
    return Decided(
        FinishedScan(
            status=status,
            captured_at=_required(fields, "captured_at"),
            receipt_json=fields.get("result"),
            captured_label=fields.get("captured_label"),
        ),
        Writes(put={"push_fence": fence, "push_deadline_ms": scan.now_ms + hold_ms}),
    )


def commit_push(scan: Scan) -> Decided[None]:
    """Record that a finished scan's push was sent, and end its claim.

    Whoever holds the claim, and again if it was recorded before. Nothing is
    written to a scan that is not finished: a tombstone stays as it is, and a
    scan that expired is not brought back as a key with no expiry.
    """
    if not _finished(scan.fields.get("status")):
        return Decided(None)
    return Decided(
        None,
        Writes(
            put={"pushed_ms": scan.now_ms},
            remove=("push_fence", "push_deadline_ms"),
        ),
    )


def release_push(scan: Scan, *, fence: str) -> Decided[None]:
    """End the push claim only while ``fence`` holds it, whatever its deadline.

    It only removes fields, so it never makes a key: a scan that is gone, and
    a tombstone, have no ``push_fence``.
    """
    if scan.fields.get("push_fence") != fence:
        return Decided(None)
    return Decided(None, Writes(remove=("push_fence", "push_deadline_ms")))
