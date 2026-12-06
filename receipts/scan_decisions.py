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

    No writer stores a scan without it, so a hash without it is a
    ``ValueError``: never a ``KeyError``, which the scan store's callers read
    as an unknown scan.
    """
    if name not in fields:
        raise ValueError(f"The scan has no {name}")
    return fields[name]


def _seconds_until(deadline_ms: int, now_ms: int) -> int:
    """The whole seconds from ``now_ms`` until ``deadline_ms``, rounded up."""
    return math.ceil((deadline_ms - now_ms) / 1000)


def _disposable_photo(scan: ServedScan) -> str | None:
    """The scan's photo ID, only when the Redis process serving it stored it.

    A scan an earlier process stored may have been rolled back by a restart
    from a snapshot, and its photo may be a filed receipt's image. A photo ID
    is named whenever it is stored, even empty, and a scan stored with no run
    ID never matches, since ``run_id`` is a str.
    """
    fields = scan.fields
    if "photo_id" in fields and fields.get("redis_run_id") == scan.run_id:
        return fields["photo_id"]
    return None


def claim(
    scan: ServedScan, *, task_id: str, fence: str, hold_ms: int
) -> Decided[Claim | Held | AlreadyFinished | None]:
    """Take a scan for reading under ``fence``, for ``hold_ms``.

    A ``processing`` scan whose claim has not reached its deadline is
    ``Held`` for the task that holds it (a copy of its own message) and None
    for any other. A finished scan is ``AlreadyFinished``, naming the photo
    of one without a receipt (``unreadable``, ``failed``) as
    ``_disposable_photo`` does, and never a receipt's. An unknown scan, a
    reservation, a tombstone and a status this module does not know are
    None. A ``queued`` scan, and a ``processing`` one with no deadline or one
    at or past it, are claimed: the claim counts in ``attempts``, and the
    scan is ``processing`` under this fence and task until ``hold_ms`` from
    now.
    """
    fields = scan.fields
    status = fields.get("status")
    deadline = fields.get("deadline_ms")
    if status == "processing" and deadline is not None and scan.now_ms < int(deadline):
        if fields.get("task_id") == task_id:
            return Decided(
                Held(seconds_left=_seconds_until(int(deadline), scan.now_ms))
            )
        return Decided(None)
    if _finished(status):
        photo_id = (
            _disposable_photo(scan) if status in {"unreadable", "failed"} else None
        )
        return Decided(AlreadyFinished(status=status, photo_id=photo_id))
    if status not in {"queued", "processing"}:
        return Decided(None)
    attempts = int(fields.get("attempts", "0")) + 1
    return Decided(
        Claim(
            fence=fence,
            attempts=attempts,
            photo_url=_required(fields, "photo_url"),
            photo_id=_disposable_photo(scan),
            captured_at=_required(fields, "captured_at"),
        ),
        Writes(
            put={
                "attempts": attempts,
                "status": "processing",
                "fence": fence,
                "task_id": task_id,
                "deadline_ms": scan.now_ms + hold_ms,
                "started_ms": scan.now_ms,
            }
        ),
    )


def release(scan: Scan, *, fence: str) -> Decided[bool]:
    """Put a scan ``fence`` claimed back in the queue, as just enqueued.

    False, writing nothing, when the scan is not ``processing`` under this
    fence. A fence past its deadline that nobody took over still releases.
    """
    fields = scan.fields
    if fields.get("status") != "processing" or fields.get("fence") != fence:
        return Decided(False)
    return Decided(
        True,
        Writes(
            put={"status": "queued", "enqueued_ms": scan.now_ms},
            remove=("fence", "deadline_ms", "task_id"),
        ),
    )


def commit(
    scan: Scan,
    *,
    fence: str,
    status: FinishedStatus,
    receipt_json: str | None,
    ttl_ms: int,
) -> Decided[bool]:
    """Record a scan's outcome under ``fence``, kept ``ttl_ms`` from now.

    True with nothing to write when this fence committed already, whatever
    the scan's status (a commit tried again after its reply was lost), so it
    is checked first. False, writing nothing, when the scan is not
    ``processing`` under this fence: another claim took it, or it was
    deleted. An empty ``receipt_json`` stores no receipt.
    """
    fields = scan.fields
    if fields.get("committed_fence") == fence:
        return Decided(True)
    if fields.get("status") != "processing" or fields.get("fence") != fence:
        return Decided(False)
    put: dict[str, str | int] = {
        "status": status,
        "finished_ms": scan.now_ms,
        "committed_fence": fence,
    }
    if receipt_json:
        put["result"] = receipt_json
    return Decided(
        True,
        Writes(
            put=put,
            remove=("fence", "deadline_ms", "task_id"),
            expire_ms=ttl_ms,
        ),
    )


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
