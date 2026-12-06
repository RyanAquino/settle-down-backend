"""Background scans and push tokens in Redis, the source of truth for both.

A scan is the hash ``scan:{owner}:{scan_id}``. It keeps the URL and the
Cloudinary public ID of its photo, never the photo itself: the upload request
hosts the photo before the scan is accepted. Every key names its owner, so
another owner's scan is never found: it is answered as unknown. A Celery
message is only a hint to look at a scan; what happens to it is decided here.
The types the calls answer with live in ``receipts.scan_decisions``, which
talks to nothing, and are re-exported here.

Every change is atomic. A change to a scan is one Lua script, and a push
token that is forgotten only while it is unchanged is one transaction
(``_transact``): the key is watched and read, the call is decided in
``receipts.scan_decisions``, and its writes are applied only if the key did
not change since the read. Every timestamp comes from Redis's own clock
(``TIME``), so the web service and the worker never compare clocks. A Redis
that answers but takes no writes for now raises ``WritesRefusedError`` from
any call with something to write, before the call has changed anything.

A scan keeps the run ID of the Redis process that stored it. Redis restarts
from its last snapshot, which can hold a scan that finished since as still
unfinished, and its photo may then be the image of a receipt the phone already
filed to Settle Up. Only a scan the running Redis stored itself, whose state
no restart can have rolled back, names its photo for destruction: ``claim``
and ``delete`` leave ``photo_id`` out for any other.

- ``recognise`` answers an upload under a known ID, before its photo is
  hosted: a replay when the photo digest matches, a conflict when it does not,
  and a deleted ID stays deleted. A new ID gets a brief reservation, a hash
  with no status that every script reads as unknown: a write, so a Redis that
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

import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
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
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    ScanStatus,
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
a key that keeps changing under it (``ContendedError``). More than the clients
that ever write one scan at once: its upload, a status check, a delete, the
worker reading it and the one sending its push. On Redis 6 a key that expired
just before the read costs one try."""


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


_LUA_HELPERS = """
local function now()
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local function record(key)
  return redis.call('HMGET', key, 'status', 'captured_at', 'result')
end

local function finished(status)
  return status == 'ready' or status == 'needs_review'
    or status == 'unreadable' or status == 'failed'
end

local function stuck(key, at, requeue_after)
  local f = redis.call('HMGET', key, 'status', 'enqueued_ms', 'deadline_ms')
  if f[1] == 'queued' then
    return (not f[2]) or at - tonumber(f[2]) >= requeue_after
  end
  if f[1] == 'processing' then
    return (not f[3]) or at >= tonumber(f[3])
  end
  return false
end

local function run_id()
  return string.match(redis.call('INFO', 'server'), 'run_id:(%x+)')
end

local function disposable_photo(key)
  local f = redis.call('HMGET', key, 'photo_id', 'redis_run_id')
  if f[1] and f[2] == run_id() then
    return f[1]
  end
  return false
end

local function known(key, digest, at, requeue_after)
  local status = redis.call('HGET', key, 'status')
  if not status then
    return nil
  end
  if status == 'deleted' then
    return {'deleted'}
  end
  if redis.call('HGET', key, 'digest') ~= digest then
    return {'conflict'}
  end
  local again = stuck(key, at, requeue_after) and 1 or 0
  local r = record(key)
  return {'replay', again, r[1], r[2], r[3]}
end
"""
"""Shared by the scripts below. ``now()`` is Redis's clock in milliseconds,
``finished`` whether a status is one a scan ends with,
``run_id()`` the running Redis process's ID, ``disposable_photo`` a scan's
photo ID only when that process stored the scan, and ``known`` answers an
upload under a known ID, or returns nil for a new one."""

_RECOGNISE = _LUA_HELPERS + """
local key = KEYS[1]
local digest, requeue_after, reserve_ms = ARGV[1], tonumber(ARGV[2]), ARGV[3]
local at = now()
local found = known(key, digest, at, requeue_after)
if found then
  return found
end
redis.call('HSET', key, 'reserved_ms', at)
redis.call('PEXPIRE', key, reserve_ms)
return {'new'}
"""
"""Returns ``{'new'}`` for an unknown ID, after reserving it, and otherwise
what ``known`` does: ``{'deleted'}``, ``{'conflict'}`` or ``{'replay',
needs_message, status, captured_at, result}``."""

_ACCEPT = _LUA_HELPERS + """
local key = KEYS[1]
local digest, photo_url, photo_id = ARGV[1], ARGV[2], ARGV[3]
local captured_at, captured_label = ARGV[4], ARGV[5]
local ttl_ms, requeue_after = ARGV[6], tonumber(ARGV[7])
local at = now()
local found = known(key, digest, at, requeue_after)
if found then
  return found
end
redis.call('DEL', key)
redis.call('HSET', key,
  'status', 'queued', 'digest', digest, 'photo_url', photo_url,
  'photo_id', photo_id, 'captured_at', captured_at, 'attempts', 0,
  'created_ms', at, 'redis_run_id', run_id())
if captured_label ~= '' then
  redis.call('HSET', key, 'captured_label', captured_label)
end
redis.call('PEXPIRE', key, ttl_ms)
local r = record(key)
return {'accepted', 1, r[1], r[2], r[3]}
"""
"""Returns ``{'accepted', 1, status, captured_at, result}`` for a new scan, and
otherwise what ``_RECOGNISE`` returns for a known ID."""

_LOOKUP = _LUA_HELPERS + """
local r = record(KEYS[1])
local again = stuck(KEYS[1], now(), tonumber(ARGV[1])) and 1 or 0
return {r[1], r[2], r[3], again}
"""

_CONFIRM = _LUA_HELPERS + """
local status = redis.call('HGET', KEYS[1], 'status')
if not status or status == 'deleted' then
  return {status, false, false}
end
local at = now()
if status == 'processing' then
  local deadline = redis.call('HGET', KEYS[1], 'deadline_ms')
  if not deadline or at >= tonumber(deadline) then
    redis.call('HSET', KEYS[1], 'status', 'queued')
    redis.call('HDEL', KEYS[1], 'fence', 'deadline_ms', 'task_id')
    status = 'queued'
  end
end
if status == 'queued' then
  redis.call('HSET', KEYS[1], 'enqueued_ms', at)
end
return record(KEYS[1])
"""

_CLAIM = _LUA_HELPERS + """
local key = KEYS[1]
local task_id, fence, hold_ms = ARGV[1], ARGV[2], tonumber(ARGV[3])
local f = redis.call('HMGET', key, 'status', 'deadline_ms', 'task_id')
local at = now()
if f[1] == 'processing' and f[2] and at < tonumber(f[2]) then
  if f[3] == task_id then
    return {0, 'held', tonumber(f[2]) - at}
  end
  return {0, f[1], false}
end
if f[1] == 'unreadable' or f[1] == 'failed' then
  return {0, f[1], disposable_photo(key)}
end
if f[1] ~= 'queued' and f[1] ~= 'processing' then
  return {0, f[1], false}
end
local attempts = redis.call('HINCRBY', key, 'attempts', 1)
redis.call('HSET', key, 'status', 'processing', 'fence', fence,
  'task_id', task_id, 'deadline_ms', at + hold_ms, 'started_ms', at)
local meta = redis.call('HMGET', key, 'photo_url', 'captured_at')
return {1, attempts, meta[1], disposable_photo(key), meta[2]}
"""
"""Returns ``{1, attempts, photo_url, photo_id, captured_at}`` for a claim,
with no ``photo_id`` for a scan an earlier Redis process stored,
``{0, 'held', ms_left}`` while this task holds the scan, and ``{0, status,
photo_id}`` when the scan is not waiting to be read, with a ``photo_id`` only
for an ``unreadable`` or ``failed`` scan the running Redis stored."""

_CLAIM_PUSH = _LUA_HELPERS + """
local key = KEYS[1]
local fence, hold_ms = ARGV[1], tonumber(ARGV[2])
local f = redis.call('HMGET', key, 'status', 'pushed_ms', 'push_fence',
  'push_deadline_ms')
if f[2] or not finished(f[1]) then
  return false
end
local at = now()
if f[3] ~= fence and f[4] and at < tonumber(f[4]) then
  return {0, tonumber(f[4]) - at}
end
redis.call('HSET', key, 'push_fence', fence, 'push_deadline_ms', at + hold_ms)
local r = record(key)
return {1, r[1], r[2], r[3], redis.call('HGET', key, 'captured_label')}
"""
"""Returns ``{1, status, captured_at, result, captured_label}`` for a claim,
also when ``fence`` already holds it, ``{0, ms_left}`` while another fence
does, and nothing for a scan with no push to send: unknown, deleted, still
going, or pushed already."""

_COMMIT_PUSH = _LUA_HELPERS + """
if finished(redis.call('HGET', KEYS[1], 'status')) then
  redis.call('HSET', KEYS[1], 'pushed_ms', now())
  redis.call('HDEL', KEYS[1], 'push_fence', 'push_deadline_ms')
end
"""
"""Writes nothing to a scan that is gone or deleted: a tombstone stays as it
is, and an expired scan is not brought back as a key with no expiry."""

_RELEASE_PUSH = """
if redis.call('HGET', KEYS[1], 'push_fence') == ARGV[1] then
  redis.call('HDEL', KEYS[1], 'push_fence', 'push_deadline_ms')
end
"""

_RELEASE = _LUA_HELPERS + """
local f = redis.call('HMGET', KEYS[1], 'status', 'fence')
if f[1] ~= 'processing' or f[2] ~= ARGV[1] then
  return 0
end
redis.call('HSET', KEYS[1], 'status', 'queued', 'enqueued_ms', now())
redis.call('HDEL', KEYS[1], 'fence', 'deadline_ms', 'task_id')
return 1
"""

_COMMIT = _LUA_HELPERS + """
local key = KEYS[1]
local fence, status, result, ttl_ms = ARGV[1], ARGV[2], ARGV[3], ARGV[4]
local f = redis.call('HMGET', key, 'status', 'fence', 'committed_fence')
if f[3] == fence then
  return 1
end
if f[1] ~= 'processing' or f[2] ~= fence then
  return 0
end
redis.call('HSET', key, 'status', status, 'finished_ms', now(),
  'committed_fence', fence)
if result ~= '' then
  redis.call('HSET', key, 'result', result)
end
redis.call('HDEL', key, 'fence', 'deadline_ms', 'task_id')
redis.call('PEXPIRE', key, ttl_ms)
return 1
"""
"""Returns 1 when the outcome was recorded, now or by an earlier call with the
same fence (a commit tried again after its reply was lost)."""

_DELETE = _LUA_HELPERS + """
local key = KEYS[1]
local ttl_ms = ARGV[1]
local at = now()
local before = {redis.call('HGET', key, 'status'), disposable_photo(key)}
redis.call('DEL', key)
redis.call('HSET', key, 'status', 'deleted', 'deleted_ms', at)
redis.call('PEXPIRE', key, ttl_ms)
return before
"""
"""Returns ``{status, photo_id}`` as the scan was before the delete, with no
``photo_id`` for a scan an earlier Redis process stored."""


_REFUSED_WRITE = re.compile(
    r"(?:Error running script .*: -|Transaction discarded because of: )?"
    r"(?:MISCONF|NOREPLICAS|READONLY) "
)
"""How Redis words a write it refuses for now, where redis-py has no exception
for it. ``MISCONF`` and ``NOREPLICAS`` have none, and their code starts the
message. Redis 6 words what a script met as ``Error running script (...): ...:
-READONLY ...``, which hides the code redis-py goes by, so there a script on a
replica raises a plain ``ResponseError`` as well. A transaction meets the
refusal at its first queued write, and redis-py raises that write's error
after its own ``_PIPELINE_ERROR``. One that starts refusing after the writes
were queued discards the transaction at ``EXEC``, as ``Transaction discarded
because of: <the refusal>`` (an ``ExecAbortError``, even for ``READONLY``)."""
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
    is raised as it is, an outcome as unknown as a lost script reply's, and
    never decided again. ``redis.Redis.transaction`` retries every
    ``WatchError``, and without end, which is why it is not used.

    A Redis that stops answering fails the call in one socket timeout, as a
    script call does, because ``_Transaction`` never connects again only to
    unwatch a connection that failed. The upload's time limit in the app
    counts one timeout for a Redis call. A connection redis-py could replace
    while it watches is refused before anything is read
    (``_refuse_replaceable``).
    """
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
                if isinstance(failure, redis.ConnectionError | redis.TimeoutError):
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


def _run(script: str, keys: Sequence[str], args: Sequence[str | int]) -> object:
    with _redis() as connection:
        return connection.register_script(script)(keys=list(keys), args=list(args))


def _hold_ms() -> int:
    """How long a claim lasts: until the run that took it is certainly over."""
    return (settings.CELERY_TASK_TIME_LIMIT + CLAIM_GRACE_SECONDS) * 1000


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _record(status: object, captured_at: object, result: object) -> ScanRecord:
    """A scan as the scripts return it; ``ScanDeletedError`` for a tombstone."""
    text = _text(status)
    if text == "deleted":
        raise ScanDeletedError
    if text not in SCAN_STATUSES:
        raise ValueError(f"Unknown scan status {text!r}")
    return ScanRecord(
        status=text,
        captured_at=_text(captured_at),
        receipt_json=None if result is None else _text(result),
    )


def _reply(value: object) -> list[object]:
    return list(cast(list[object], value))


def _known(reply: list[object]) -> Accepted:
    """A known ID as ``recognise`` and ``accept`` answer it, or a new scan.

    Raises ``ScanDeletedError`` or ``ScanConflictError``.
    """
    outcome = _text(reply[0])
    if outcome == "deleted":
        raise ScanDeletedError
    if outcome == "conflict":
        raise ScanConflictError
    return Accepted(
        record=_record(*reply[2:5]),
        created=outcome == "accepted",
        needs_message=reply[1] == 1,
    )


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
    reply = _reply(
        _run(
            _RECOGNISE,
            (_state_key(owner, scan_id),),
            (
                digest,
                settings.SCAN_REQUEUE_AFTER * 1000,
                RESERVATION_SECONDS * 1000,
            ),
        )
    )
    if _text(reply[0]) == "new":
        return None
    return _known(reply)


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
    return _known(
        _reply(
            _run(
                _ACCEPT,
                (_state_key(owner, scan_id),),
                (
                    digest,
                    photo_url,
                    photo_id,
                    captured_at,
                    captured_label or "",
                    settings.SCAN_RESULT_TTL * 1000,
                    settings.SCAN_REQUEUE_AFTER * 1000,
                ),
            )
        )
    )


def lookup(owner: str, scan_id: str) -> tuple[ScanRecord, bool]:
    """A scan and whether it needs a new message, because it is stuck.

    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    status, captured_at, result, stuck = _reply(
        _run(
            _LOOKUP,
            (_state_key(owner, scan_id),),
            (settings.SCAN_REQUEUE_AFTER * 1000,),
        )
    )
    if status is None:
        raise KeyError(scan_id)
    return _record(status, captured_at, result), stuck == 1


def confirm(owner: str, scan_id: str) -> ScanRecord:
    """Record that a message for the scan was just published.

    A stuck ``processing`` scan goes back to ``queued`` for the new message.
    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    status, captured_at, result = _reply(
        _run(_CONFIRM, (_state_key(owner, scan_id),), ())
    )
    if status is None:
        raise KeyError(scan_id)
    return _record(status, captured_at, result)


def claim(
    owner: str, scan_id: str, *, task_id: str, fence: str
) -> Claim | Held | AlreadyFinished | None:
    """Take a scan for reading.

    ``Held`` while this task's own claim lasts (look again after it),
    ``AlreadyFinished`` for a scan an earlier run finished, and None when the
    scan is unknown, deleted, or held by another message.
    """
    reply = _reply(
        _run(_CLAIM, (_state_key(owner, scan_id),), (task_id, fence, _hold_ms()))
    )
    if reply[0] != 1:
        status = None if reply[1] is None else _text(reply[1])
        if status == "held":
            return Held(seconds_left=math.ceil(cast(int, reply[2]) / 1000))
        if status in FINISHED_STATUSES:
            return AlreadyFinished(
                status=status,
                photo_id=None if reply[2] is None else _text(reply[2]),
            )
        return None
    _, attempts, photo_url, photo_id, captured_at = reply
    return Claim(
        fence=fence,
        attempts=cast(int, attempts),
        photo_url=_text(photo_url),
        photo_id=None if photo_id is None else _text(photo_id),
        captured_at=_text(captured_at),
    )


def release(owner: str, scan_id: str, *, fence: str) -> bool:
    """Put a claimed scan back in the queue; False when the claim was lost."""
    return _run(_RELEASE, (_state_key(owner, scan_id),), (fence,)) == 1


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
    return (
        _run(
            _COMMIT,
            (_state_key(owner, scan_id),),
            (fence, status, receipt_json or "", settings.SCAN_RESULT_TTL * 1000),
        )
        == 1
    )


def delete(owner: str, scan_id: str) -> Discarded:
    """Leave a tombstone in place of the scan, and say what the scan was.

    The photo stays hosted: whether it goes is the caller's decision.
    """
    status, photo_id = _reply(
        _run(_DELETE, (_state_key(owner, scan_id),), (settings.SCAN_RESULT_TTL * 1000,))
    )
    return Discarded(
        status=None if status is None else _text(status),
        photo_id=None if photo_id is None else _text(photo_id),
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
    reply = _run(_CLAIM_PUSH, (_state_key(owner, scan_id),), (fence, _hold_ms()))
    if reply is None:
        return None
    claimed, *rest = _reply(reply)
    if claimed != 1:
        return PushHeld(seconds_left=math.ceil(cast(int, rest[0]) / 1000))
    status, captured_at, result, label = rest
    record = _record(status, captured_at, result)
    return FinishedScan(
        status=cast(FinishedStatus, record.status),
        captured_at=record.captured_at,
        receipt_json=record.receipt_json,
        captured_label=None if label is None else _text(label),
    )


def commit_push(owner: str, scan_id: str) -> None:
    """Record that the scan's push was sent, so no message is handed it again.

    It needs no fence: a push that was sent stays sent, whoever holds the
    claim by now.
    """
    _run(_COMMIT_PUSH, (_state_key(owner, scan_id),), ())


def release_push(owner: str, scan_id: str, *, fence: str) -> None:
    """Give the push claimed under ``fence`` back, so a retry can claim it at once."""
    _run(_RELEASE_PUSH, (_state_key(owner, scan_id),), (fence,))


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
