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
Nothing a decision does can reach Redis while the key is watched. ``lookup``
writes nothing, so it answers alone, on a scan read with no watch.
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


def _scan_status(status: str | None) -> TypeIs[ScanStatus]:
    """Whether ``status`` is one a scan the calls answer with can have."""
    return status in SCAN_STATUSES


def _record(fields: Mapping[str, str]) -> ScanRecord:
    """A scan with a status, as the calls answer with it.

    Raises ``ScanDeletedError`` for a tombstone, and ``ValueError`` for a
    status no writer stores.
    """
    status = fields.get("status")
    if status == "deleted":
        raise ScanDeletedError
    if not _scan_status(status):
        raise ValueError(f"Unknown scan status {status!r}")
    return ScanRecord(
        status=status,
        captured_at=_required(fields, "captured_at"),
        receipt_json=fields.get("result"),
    )


def _past_deadline(scan: Scan) -> bool:
    """Whether a ``processing`` scan's claim has ended: its deadline has come,
    or it has none."""
    deadline = scan.fields.get("deadline_ms")
    return deadline is None or scan.now_ms >= int(deadline)


def _stuck(scan: Scan, requeue_after_ms: int) -> bool:
    """Whether the scan needs a new message to be read.

    A ``queued`` scan does when no message was recorded for it in
    ``requeue_after_ms``, or ever, and a ``processing`` one when its claim
    has ended. No other scan does.
    """
    fields = scan.fields
    status = fields.get("status")
    if status == "queued":
        enqueued = fields.get("enqueued_ms")
        return enqueued is None or scan.now_ms - int(enqueued) >= requeue_after_ms
    if status == "processing":
        return _past_deadline(scan)
    return False


def _known(scan: Scan, *, digest: str, requeue_after_ms: int) -> Accepted | None:
    """An upload under the scan's ID, when it is known; None for a new ID.

    A scan with no status is new: unknown, expired, or only reserved. A
    tombstone raises ``ScanDeletedError``, before the digest is compared,
    since it has none, and a scan with another digest, or none, raises
    ``ScanConflictError``. Any other scan is a replay, which asks for a
    message when it is stuck.
    """
    fields = scan.fields
    status = fields.get("status")
    if status is None:
        return None
    if status == "deleted":
        raise ScanDeletedError
    if fields.get("digest") != digest:
        raise ScanConflictError
    return Accepted(
        record=_record(fields),
        created=False,
        needs_message=_stuck(scan, requeue_after_ms),
    )


def recognise(
    scan: Scan, *, digest: str, requeue_after_ms: int, reserve_ms: int
) -> Decided[Accepted | None]:
    """An upload under a known ID (see ``_known``), or a new ID reserved.

    A new ID is reserved for ``reserve_ms``: a hash with no status, which
    every call reads as unknown. Reserving one again starts its time again.
    """
    known = _known(scan, digest=digest, requeue_after_ms=requeue_after_ms)
    if known is not None:
        return Decided(known)
    return Decided(None, Writes(put={"reserved_ms": scan.now_ms}, expire_ms=reserve_ms))


def accept(
    scan: ServedScan,
    *,
    digest: str,
    photo_url: str,
    photo_id: str,
    captured_at: str,
    captured_label: str | None,
    ttl_ms: int,
    requeue_after_ms: int,
) -> Decided[Accepted]:
    """Store a new scan, ``queued`` for ``ttl_ms``, or answer a known ID.

    A known ID is answered as ``recognise`` answers it, and nothing is
    written. Any other replaces what is at the key, a reservation or
    nothing: the scan keeps its photo's reference, the capture time (and how
    the phone shows it, when it sent that), no claim yet, and the run ID of
    the Redis process serving the call, which alone may name its photo.
    """
    known = _known(scan, digest=digest, requeue_after_ms=requeue_after_ms)
    if known is not None:
        return Decided(known)
    put: dict[str, str | int] = {
        "status": "queued",
        "digest": digest,
        "photo_url": photo_url,
        "photo_id": photo_id,
        "captured_at": captured_at,
        "attempts": 0,
        "created_ms": scan.now_ms,
        "redis_run_id": scan.run_id,
    }
    if captured_label:
        put["captured_label"] = captured_label
    return Decided(
        Accepted(
            record=ScanRecord(
                status="queued", captured_at=captured_at, receipt_json=None
            ),
            created=True,
            needs_message=True,
        ),
        Writes(drop=True, put=put, expire_ms=ttl_ms),
    )


def lookup(scan: Scan, *, requeue_after_ms: int) -> tuple[ScanRecord, bool] | None:
    """A scan and whether it is stuck; None for one with no status.

    It writes nothing. Raises ``ScanDeletedError`` for a tombstone.
    """
    if scan.fields.get("status") is None:
        return None
    return _record(scan.fields), _stuck(scan, requeue_after_ms)


def confirm(scan: Scan) -> Decided[ScanRecord | None]:
    """Record that a message for the scan was just published.

    A ``queued`` scan records when, and a ``processing`` one whose claim has
    ended goes back to ``queued`` first, losing its claim. Any other scan is
    left as it is. None for a scan with no status, and ``ScanDeletedError``
    for a tombstone.
    """
    fields = scan.fields
    if fields.get("status") is None:
        return Decided(None)
    record = _record(fields)
    if record.status == "processing" and _past_deadline(scan):
        return Decided(
            ScanRecord(
                status="queued",
                captured_at=record.captured_at,
                receipt_json=record.receipt_json,
            ),
            Writes(
                put={"status": "queued", "enqueued_ms": scan.now_ms},
                remove=("fence", "deadline_ms", "task_id"),
            ),
        )
    if record.status == "queued":
        return Decided(record, Writes(put={"enqueued_ms": scan.now_ms}))
    return Decided(record)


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


def delete(scan: ServedScan, *, ttl_ms: int) -> Decided[Discarded]:
    """Leave a tombstone for ``ttl_ms`` in place of whatever is at the key.

    The answer is the scan as it was: its status, None for one with no
    status, and its photo as ``_disposable_photo`` names it. A tombstone is
    written again, and its time starts again.
    """
    return Decided(
        Discarded(status=scan.fields.get("status"), photo_id=_disposable_photo(scan)),
        Writes(
            drop=True,
            put={"status": "deleted", "deleted_ms": scan.now_ms},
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
