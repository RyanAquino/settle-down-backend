"""Background scans and push tokens in Redis, the source of truth for both.

A scan is the hash ``scan:{owner}:{scan_id}``. It keeps the URL and the
Cloudinary public ID of its photo, never the photo itself: the upload request
hosts the photo before the scan is accepted. Every key names its owner, so
another owner's scan is never found: it is answered as unknown. A Celery
message is only a hint to look at a scan; what happens to it is decided here.
The types the calls answer with live in ``receipts.scan_decisions``, which
talks to nothing, and are re-exported here.

Every change is atomic. Each call that may change a scan, and forgetting a
push token only while it is unchanged, is one transaction (``_transact``):
the key is watched and read, the call is decided in
``receipts.scan_decisions``, and its writes are applied only if the key did
not change, or expire, since the read. ``lookup`` only reads, and reads the
scan and the clock together, in one ``MULTI``/``EXEC``. Every timestamp comes
from Redis's own clock (``TIME``), so the web service and the worker never
compare clocks. A Redis that answers but takes no writes for now raises
``WritesRefusedError`` from any call with something to write, before the call
has changed anything.

A transaction costs a round trip for each command it sends before it decides
(``WATCH``, then each read), and one more for its writes, which go out with
``MULTI`` and ``EXEC`` together, or for the ``UNWATCH`` of a call with nothing
to write: four for a scan call, five for one that also reads the Redis run ID
(``accept``, ``claim``, ``delete``), and three for the push token. A call
whose decision raises (``ScanDeletedError``, ``ScanConflictError``, an unknown
status) sends neither, and redis-py still counts one whose write Redis
refused as watching: either way its connection is closed (``_Transaction``),
and the next call connects again first. A Redis that stops answering still
fails the call in one socket timeout (see ``_transact``).

A key that expires between a transaction's read and its write must make Redis
refuse the write, or the write would make the key again, with no expiry.
Redis does so from 6.0.15 on the 6.0 line and from 6.2.5, which is why the
scan store needs one of those or later: measured, 6.0.8 to 6.0.14 and 6.2.0
to 6.2.4 applied the write to a new hash.

A scan keeps the run ID of the Redis process that stored it. Redis restarts
from its last snapshot, which can hold a scan that finished since as still
unfinished, and its photo may then be the image of a receipt the phone already
filed to Settle Up. Only a scan the running Redis stored itself, whose state
no restart can have rolled back, names its photo for destruction: ``claim``
and ``delete`` leave ``photo_id`` out for any other.

- ``recognise`` answers an upload under a known ID, before its photo is
  hosted: a replay when the photo digest matches, a conflict when it does not,
  and a deleted ID stays deleted. A new ID gets a brief reservation, a hash
  with no status that every call reads as unknown: a write, so a Redis that
  refuses writes (a failed snapshot, a replica after a failover) fails the
  upload before its photo is hosted, not after.
- ``accept`` stores a ``queued`` scan with its hosted photo's reference in
  place of the reservation, or answers as ``recognise`` does when the ID
  became known in the meantime.
- ``claim`` moves a scan from ``queued`` to ``processing`` with a fresh fence
  token and a deadline (the hard time limit plus ``CLAIM_GRACE_SECONDS``, a
  minute for the worker to notice and record what happened), so a duplicate
  message finds it taken. It also takes back a scan whose deadline has passed.
  A message whose own task holds the scan (the same task ID: a copy Celery put
  back after the visibility timeout while the first delivery still waited or
  ran, or a redelivery after its worker child died or its worker lost the
  broker connection) finds it ``held`` and looks again at the deadline, so a
  live claim is never taken. Every claim counts.
  A message that finds the scan finished learns its status (and the photo of
  one without a receipt), so it can queue what the run that finished it may
  not have.
- ``commit`` records the outcome only while the fence still matches and the
  scan was not deleted. The same fence committing again is acknowledged and
  changes nothing, so a commit whose reply was lost can be tried again.
- ``release`` gives a claimed scan back to the queue for a retry.
- ``delete`` leaves a tombstone for ``SCAN_RESULT_TTL``, whether or not the
  scan existed, so a late upload of a discarded scan stays refused. It says
  what the scan was, so the caller can destroy the photo of one without a
  receipt.
- ``claim_push`` hands a finished scan's push to one run at a time, under a
  fence and until a deadline, as ``claim`` does the scan: a message that finds
  the push held looks again at the deadline, so a duplicate never sends while
  the first run may. A claim nobody ended (its run died, or its last scan
  store call failed) therefore delays the push, and never loses it. The same
  fence claiming again is handed the scan again, so a claim whose reply was
  lost can be tried again. ``commit_push`` records that the push was sent,
  after which no message is handed it, and ``release_push`` gives a claim back
  for a retry.
- ``lookup`` says whether a scan is stuck: ``queued`` with no enqueue for
  ``SCAN_REQUEUE_AFTER``, or ``processing`` past its deadline. ``confirm``
  records a new enqueue after its message was published.
"""

import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import cast

import redis
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django_redis import get_redis_connection
from redis.client import Pipeline
from redis.connection import Connection
from redis.typing import EncodableT, FieldT

from receipts import scan_decisions
from receipts.scan_decisions import (
    FINISHED_STATUSES,
    SCAN_STATUSES,
    Accepted,
    AlreadyFinished,
    Claim,
    Decided,
    Discarded,
    FinishedScan,
    FinishedStatus,
    Held,
    PushHeld,
    Scan,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    ScanStatus,
    ServedScan,
    Writes,
)

__all__ = [
    "CLAIM_GRACE_SECONDS",
    "FINISHED_STATUSES",
    "PUSH_TOKEN_TTL_SECONDS",
    "RESERVATION_SECONDS",
    "SCAN_STATUSES",
    "TRANSACTION_TRIES",
    "Accepted",
    "AlreadyFinished",
    "Claim",
    "ContendedError",
    "Discarded",
    "FinishedScan",
    "FinishedStatus",
    "Held",
    "PushHeld",
    "ScanConflictError",
    "ScanDeletedError",
    "ScanRecord",
    "ScanStatus",
    "WritesRefusedError",
    "accept",
    "claim",
    "claim_push",
    "commit",
    "commit_push",
    "confirm",
    "delete",
    "forget_push_token",
    "lookup",
    "push_token",
    "recognise",
    "release",
    "release_push",
    "set_push_token",
]

PUSH_TOKEN_TTL_SECONDS = 90 * 24 * 60 * 60
RESERVATION_SECONDS = 60
"""How long ``recognise`` reserves a new ID; a scan accepted after it expired
is stored all the same, so it only bounds what a failed upload leaves."""
CLAIM_GRACE_SECONDS = 60
TRANSACTION_TRIES = 5
"""How many times a transaction reads, decides and writes before it gives up on
a key that keeps changing under it (``ContendedError``). Five clients ever
write one scan at once: its upload, a status check, a delete, the worker
reading it and the one sending its push. The call is one of them, so it
outlasts each of the other four changing the scan once. On Redis 6 a key
that expired just before the read costs one try."""


class WritesRefusedError(redis.ResponseError):
    """Redis answered, but it takes no writes for now.

    It could not save a snapshot (``MISCONF``, with Redis's default
    ``stop-writes-on-bgsave-error``), it is a replica, as the one at the
    address can be after a failover (``READONLY``), or it has too few replicas
    (``NOREPLICAS``). That says nothing about the scan or about the call that
    met it, and it passes when Redis takes writes again, so a caller can treat
    it as a Redis it cannot reach. Any other ``ResponseError`` is a fault in
    the call itself.
    """


class ContendedError(redis.WatchError):
    """The key changed between the read and the write, on every try.

    Other clients wrote it ``TRANSACTION_TRIES`` times in a row, and nothing of
    the call was written, so the call can be made again. It passes, as a Redis
    that cannot be reached does: few clients ever write one key at once.
    """


_REFUSED_WRITE = re.compile(
    r"(?:Transaction discarded because of: )?(?:MISCONF|NOREPLICAS|READONLY) "
)
"""How Redis words a write it refuses for now, where redis-py has no exception
for it. ``MISCONF`` and ``NOREPLICAS`` have none, and their code starts the
message; ``READONLY`` is a ``ReadOnlyError``. A transaction meets the refusal
at its first queued write, which discards it, and redis-py raises that write's
error after its own ``_PIPELINE_ERROR``, a ``ReadOnlyError`` still for
``READONLY``. One that Redis starts refusing after its writes were queued is
discarded at ``EXEC``, as ``Transaction discarded because of: <the refusal>``:
an ``ExecAbortError`` whatever the refusal, which is why ``READONLY`` is
worded here too."""
_PIPELINE_ERROR = " of pipeline caused error: "
"""What redis-py puts between a transaction's failed command, ``Command # n
(<the command>)``, and Redis's error. The command is echoed with the key and
up to 100 characters of what it writes, so the last occurrence is the one
before Redis's own words."""


@contextmanager
def _redis() -> Iterator[redis.Redis]:
    """The Redis connection, for one scan store call.

    A write Redis refuses for now is raised as ``WritesRefusedError``, in
    Redis's own words: the command redis-py echoes before a transaction's
    error is left out, since it holds the key, with the owner and the scan
    ID, and what was written, and the error is logged. Every other error is
    raised as it is.
    """
    try:
        yield cast(redis.Redis, get_redis_connection())
    except redis.ResponseError as error:
        said = str(error).rpartition(_PIPELINE_ERROR)[2]
        if isinstance(error, redis.ReadOnlyError) or _REFUSED_WRITE.match(said):
            raise WritesRefusedError(said) from error
        raise


class _Transaction(Pipeline):
    """A transaction on the scan store's Redis that never waits on it twice.

    redis-py's ``reset`` sends ``UNWATCH`` whenever the pipeline still
    watches, and it resets the pipeline after a command fails, again when
    ``execute`` ends and again when the ``with`` block does. A connection that
    failed is already closed, so each of those connects to a Redis that
    stopped answering and waits another socket timeout for it: measured, a
    stalled Redis held a call three timeouts, and the connection was never
    given back to the pool. A closed connection has no watch left to end, and
    closing one ends its watch, so this ``reset`` closes a connection that
    still watches instead of unwatching it, and never talks to Redis.
    """

    def __init__(self, client: redis.Redis) -> None:
        super().__init__(
            client.connection_pool,
            client.response_callbacks,
            transaction=True,
            shard_hint=None,
        )

    def reset(self) -> None:  # type: ignore[override]
        """Close a connection that still watches, then give it back to the pool.

        mypy holds this to the ``RESET`` command of redis-py's command mixins,
        which ``Pipeline.reset`` already shadows.
        """
        if self.watching and self.connection is not None:
            self.connection.disconnect()
            self.watching = False
        super().reset()


def _refuse_replaceable(connection: Connection) -> None:
    """Refuse a watching connection that redis-py may replace with another.

    With a health check (``health_check_interval``) and a retry, redis-py
    answers a failed check by sending the next command on a new connection,
    which watches nothing, and says nothing of it: the transaction would
    write on a stale read. The project's cache turns on neither, but
    ``REDIS_URL`` can turn on both, so the connection that watches is checked
    as redis-py built it.
    """
    interval = connection.health_check_interval
    retries = connection.retry.get_retries()
    if interval and retries:
        raise ImproperlyConfigured(
            "The scan store needs Redis connections that are never replaced "
            "while they watch a key, but these check their health "
            f"(health_check_interval={interval}) and retry ({retries} "
            "retries), so redis-py answers a failed check by sending the "
            "transaction on a new connection that watches nothing. Set "
            "health_check_interval to 0, or drop the retries (retry_on_timeout, "
            "retry_on_error, retry), in REDIS_URL or the cache's "
            "CONNECTION_POOL_KWARGS."
        )


def _transact[Read, Answer](
    key: str,
    read: Callable[[redis.Redis, str], Read],
    decide: Callable[[Read], Decided[Answer]],
) -> Answer:
    """Decide a call on what ``read`` finds at ``key``, and write it atomically.

    Each try watches the key, reads it on the watching connection, decides,
    and sends the decision's writes in one ``MULTI``/``EXEC``, which Redis
    applies only if the key did not change since the watch. When it did
    (another client wrote it, or it expired), ``EXEC`` answers nil and
    nothing was applied, so the call reads and decides again, at most
    ``TRANSACTION_TRIES`` times, and then raises ``ContendedError``. A
    decision with nothing to write sends no ``EXEC``: the watch is ended and
    the connection given back, so a Redis that refuses writes still answers
    such a call.

    A ``WatchError`` is not always a lost watch. redis-py raises one, with the
    failure as its context, when the connection fails while it watches, also
    after Redis applied the ``EXEC`` and only its reply was lost. Deciding
    again would read the call's own write and answer as if another call had
    made it: an upload's ``accept`` would answer a replay, and the upload
    would destroy the photo of the scan it had just stored. So that failure
    is raised as it is, an outcome as unknown as any lost reply's, and never
    decided again. ``redis.Redis.transaction`` retries every
    ``WatchError``, and without end, which is why it is not used. redis-py
    raises the ``WatchError`` of a changed key outside any handler of its
    own, so Python gives it as context the exception the caller is handling,
    if any, which can be a Redis error of the caller's: only a context other
    than that exception is a failure of this call.

    A Redis that stops answering fails the call in one socket timeout, as a
    single command does, because ``_Transaction`` never connects again only
    to unwatch a connection that failed. The upload's time limit in the app
    counts one timeout for a Redis call. A connection redis-py could replace
    while it watches is refused before anything is read
    (``_refuse_replaceable``).
    """
    handled = sys.exception()
    with _redis() as client, _Transaction(client) as transaction:
        for _ in range(TRANSACTION_TRIES):
            try:
                transaction.watch(key)
                _refuse_replaceable(cast(Connection, transaction.connection))
                decided = decide(read(transaction, key))
                if decided.writes is None:
                    transaction.unwatch()
                else:
                    transaction.multi()
                    _queue(transaction, key, decided.writes)
                    transaction.execute()
            except redis.WatchError as lost:
                failure = lost.__context__
                if failure is not handled and isinstance(
                    failure, redis.ConnectionError | redis.TimeoutError
                ):
                    raise failure from None
            else:
                return decided.answer
    raise ContendedError(
        f"Another client changed the key on each of {TRANSACTION_TRIES} tries"
    )


def _queue(transaction: redis.Redis, key: str, writes: Writes) -> None:
    """Queue ``writes`` to ``key`` in the transaction, in the order ``Writes`` gives."""
    if writes.drop:
        transaction.delete(key)
    if writes.put:
        transaction.hset(key, mapping=cast(Mapping[FieldT, EncodableT], writes.put))
    if writes.remove:
        transaction.hdel(key, *writes.remove)
    if writes.expire_ms is not None:
        transaction.pexpire(key, writes.expire_ms)


def _state_key(owner: str, scan_id: str) -> str:
    return f"scan:{owner}:{scan_id}"


def _push_token_key(owner: str) -> str:
    return f"push-token:{owner}"


def _hold_ms() -> int:
    """How long a claim lasts: until the run that took it is certainly over."""
    return (settings.CELERY_TASK_TIME_LIMIT + CLAIM_GRACE_SECONDS) * 1000


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def recognise(owner: str, scan_id: str, *, digest: str) -> Accepted | None:
    """An upload of a photo with this digest under a known ID; None for a new ID.

    A known ID is a replay (an ``Accepted`` that was not ``created``), and
    stuck scans ask for a message as ``lookup`` says, so the caller hosts the
    photo of a new scan only. A new ID is reserved for ``RESERVATION_SECONDS``
    first, so a Redis that refuses writes raises here, before anything is
    hosted; the reservation is unknown to every other call.

    Raises ``ScanDeletedError`` or ``ScanConflictError`` (another photo under
    this ID).
    """
    requeue_after_ms = settings.SCAN_REQUEUE_AFTER * 1000
    return _transact(
        _state_key(owner, scan_id),
        _scan,
        lambda scan: scan_decisions.recognise(
            scan,
            digest=digest,
            requeue_after_ms=requeue_after_ms,
            reserve_ms=RESERVATION_SECONDS * 1000,
        ),
    )


def accept(
    owner: str,
    scan_id: str,
    *,
    digest: str,
    photo_url: str,
    photo_id: str,
    captured_at: str,
    captured_label: str | None,
) -> Accepted:
    """Store a new scan with its hosted photo's reference, in place of its reservation.

    An ID that became known since ``recognise`` said it was new is answered
    as ``recognise`` would answer it, and stores nothing: ``created`` is False.
    ``captured_label`` is the capture time as the phone shows it, for the push.

    Raises ``ScanDeletedError`` or ``ScanConflictError`` (another photo under
    this ID).
    """
    ttl_ms = settings.SCAN_RESULT_TTL * 1000
    requeue_after_ms = settings.SCAN_REQUEUE_AFTER * 1000
    return _transact(
        _state_key(owner, scan_id),
        _served_scan,
        lambda scan: scan_decisions.accept(
            scan,
            digest=digest,
            photo_url=photo_url,
            photo_id=photo_id,
            captured_at=captured_at,
            captured_label=captured_label,
            ttl_ms=ttl_ms,
            requeue_after_ms=requeue_after_ms,
        ),
    )


def lookup(owner: str, scan_id: str) -> tuple[ScanRecord, bool]:
    """A scan and whether it needs a new message, because it is stuck.

    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    with _redis() as client:
        scan = _scan_at_once(client, _state_key(owner, scan_id))
    found = scan_decisions.lookup(
        scan, requeue_after_ms=settings.SCAN_REQUEUE_AFTER * 1000
    )
    if found is None:
        raise KeyError(scan_id)
    return found


def confirm(owner: str, scan_id: str) -> ScanRecord:
    """Record that a message for the scan was just published.

    A stuck ``processing`` scan goes back to ``queued`` for the new message.
    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    record = _transact(_state_key(owner, scan_id), _scan, scan_decisions.confirm)
    if record is None:
        raise KeyError(scan_id)
    return record


def claim(
    owner: str, scan_id: str, *, task_id: str, fence: str
) -> Claim | Held | AlreadyFinished | None:
    """Take a scan for reading.

    ``Held`` while this task's own claim lasts (look again after it),
    ``AlreadyFinished`` for a scan an earlier run finished, and None when the
    scan is unknown, deleted, or held by another message.
    """
    hold_ms = _hold_ms()
    return _transact(
        _state_key(owner, scan_id),
        _served_scan,
        lambda scan: scan_decisions.claim(
            scan, task_id=task_id, fence=fence, hold_ms=hold_ms
        ),
    )


def release(owner: str, scan_id: str, *, fence: str) -> bool:
    """Put a claimed scan back in the queue; False when the claim was lost."""
    return _transact(
        _state_key(owner, scan_id),
        _scan,
        lambda scan: scan_decisions.release(scan, fence=fence),
    )


def commit(
    owner: str,
    scan_id: str,
    *,
    fence: str,
    status: FinishedStatus,
    receipt_json: str | None,
) -> bool:
    """Record a scan's outcome; False when the claim was lost or it was deleted.

    True again for the same fence once it committed, so a caller that lost the
    reply can try again and still learn the outcome was recorded.
    """
    ttl_ms = settings.SCAN_RESULT_TTL * 1000
    return _transact(
        _state_key(owner, scan_id),
        _scan,
        lambda scan: scan_decisions.commit(
            scan,
            fence=fence,
            status=status,
            receipt_json=receipt_json,
            ttl_ms=ttl_ms,
        ),
    )


def delete(owner: str, scan_id: str) -> Discarded:
    """Leave a tombstone in place of the scan, and say what the scan was.

    The photo stays hosted: whether it goes is the caller's decision.
    """
    ttl_ms = settings.SCAN_RESULT_TTL * 1000
    return _transact(
        _state_key(owner, scan_id),
        _served_scan,
        lambda scan: scan_decisions.delete(scan, ttl_ms=ttl_ms),
    )


def claim_push(
    owner: str, scan_id: str, *, fence: str
) -> FinishedScan | PushHeld | None:
    """Take a finished scan's push for the caller to send, under ``fence``.

    ``PushHeld`` while another run's claim lasts (look again after it), and
    None when there is no push to send: the scan is unknown, deleted or still
    going, or its push was sent. The same fence is handed the scan again, so a
    caller that lost the reply can ask again. A claim lasts as long as a scan's
    (see ``claim``), so it has ended by itself once its run cannot be sending.
    """
    hold_ms = _hold_ms()
    return _transact(
        _state_key(owner, scan_id),
        _scan,
        lambda scan: scan_decisions.claim_push(scan, fence=fence, hold_ms=hold_ms),
    )


def commit_push(owner: str, scan_id: str) -> None:
    """Record that the scan's push was sent, so no message is handed it again.

    It needs no fence: a push that was sent stays sent, whoever holds the
    claim by now.
    """
    _transact(_state_key(owner, scan_id), _scan, scan_decisions.commit_push)


def release_push(owner: str, scan_id: str, *, fence: str) -> None:
    """Give the push claimed under ``fence`` back, so a retry can claim it at once."""
    _transact(
        _state_key(owner, scan_id),
        _scan,
        lambda scan: scan_decisions.release_push(scan, fence=fence),
    )


def _scan(client: redis.Redis, key: str) -> Scan:
    """The scan at ``key``, and Redis's clock in milliseconds after reading it.

    Both are read on the watching connection, so the write the call decides on
    them is applied only if the scan did not change, or expire, since.
    """
    fields = client.hgetall(key)
    return _as_scan(fields, client.time())


def _scan_at_once(client: redis.Redis, key: str) -> Scan:
    """The scan at ``key`` and Redis's clock, read together in one round trip.

    The two reads go in one ``MULTI``/``EXEC``, so no other client's command
    comes between them, and with no ``WATCH``: a call that only reads has no
    write to guard. Watching nothing, it fails in one socket timeout when
    Redis stops answering, with nothing to unwatch.
    """
    with client.pipeline() as reading:
        reading.hgetall(key)
        reading.time()
        fields, clock = reading.execute()
    return _as_scan(fields, clock)


def _as_scan(fields: Mapping[bytes | str, bytes | str], clock: tuple[int, int]) -> Scan:
    """A scan's hash and Redis's ``TIME`` as the decisions read them: text,
    and milliseconds."""
    seconds, microseconds = clock
    return Scan(
        fields={_text(name): _text(value) for name, value in fields.items()},
        now_ms=seconds * 1000 + microseconds // 1000,
    )


def _served_scan(client: redis.Redis, key: str) -> ServedScan:
    """The scan at ``key`` as ``_scan`` reads it, and the ID of the Redis
    process that serves it.

    ``INFO`` is read on the watching connection, so the ID is the one of the
    process that would apply the write: a restart or a failover in between
    closes the connection, and the call fails. redis-py reads an ID made of
    decimal digits alone as an int, which ``str`` gives back without its
    leading zeros. A scan an earlier version of the store kept that ID for in
    full then names no photo, which keeps the photo.
    """
    scan = _scan(client, key)
    return ServedScan(
        fields=scan.fields,
        now_ms=scan.now_ms,
        run_id=str(client.info("server")["run_id"]),
    )


def _token(client: redis.Redis, key: str) -> str | None:
    """The push token stored at ``key``, or None."""
    token = client.get(key)
    return None if token is None else _text(token)


def set_push_token(owner: str, token: str) -> None:
    with _redis() as connection:
        connection.set(_push_token_key(owner), token, ex=PUSH_TOKEN_TTL_SECONDS)


def push_token(owner: str) -> str | None:
    with _redis() as connection:
        return _token(connection, _push_token_key(owner))


def forget_push_token(owner: str, token: str | None = None) -> None:
    """Forget the owner's push token; with ``token``, only while it is that one.

    A token the phone registers between the read and the write makes the
    transaction read again, and is kept.
    """
    key = _push_token_key(owner)
    if token is None:
        with _redis() as connection:
            connection.delete(key)
    else:
        _transact(
            key, _token, lambda stored: scan_decisions.forget_token(stored, token)
        )
