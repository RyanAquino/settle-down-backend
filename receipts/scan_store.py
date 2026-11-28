"""Background scans and push tokens in Redis, the source of truth for both.

A scan is the hash ``scan:{owner}:{scan_id}`` and, until it ends, its photo at
``scan:{owner}:{scan_id}:photo``. Every key names its owner, so another owner's
scan is never found: it is answered as unknown. A Celery message is only a
hint to look at a scan; what happens to it is decided here.

Every change is one Lua script, so it is atomic, and every timestamp comes
from Redis's own clock (``TIME``), so the web service and the worker never
compare clocks.

- ``accept`` stores the photo and a ``queued`` scan, unless the photos not yet
  read would pass ``SCAN_PENDING_BYTES_MAX``. A known ID is a replay when the
  photo digest matches and a conflict when it does not; a deleted one stays
  deleted.
- ``claim`` moves a scan from ``queued`` to ``processing`` with a fresh fence
  token and a deadline (the hard time limit plus a minute), so a duplicate
  message finds it taken. It also takes back a scan whose deadline has passed.
  A message whose own task holds the scan (the same task ID: a copy Celery put
  back after the visibility timeout while the first delivery still waited or
  ran, or a redelivery after its worker died) finds it ``held`` and looks
  again at the deadline, so a live claim is never taken. Every claim counts.
- ``commit`` records the outcome only while the fence still matches and the
  scan was not deleted, and drops the photo and its pending bytes. The same
  fence committing again is acknowledged and changes nothing, so a commit
  whose reply was lost can be tried again.
- ``release`` gives a claimed scan back to the queue for a retry.
- ``delete`` leaves a tombstone for ``SCAN_RESULT_TTL``, whether or not the
  scan existed, so a late upload of a discarded scan stays refused.
- ``claim_push`` hands a finished scan to one push: a duplicate message finds
  the push claimed and sends nothing. ``release_push`` gives it back for a
  retry.
- ``lookup`` says whether a scan is stuck: ``queued`` with no enqueue for
  ``SCAN_REQUEUE_AFTER``, or ``processing`` past its deadline. ``confirm``
  records a new enqueue after its message was published.

The pending bytes are a counter with each photo's size and expiry beside it.
Every script that ends a photo releases its bytes, and ``accept`` first
releases those of photos that expired, so the counter cannot drift.

A scan upload is only accepted once its writes are on disk: ``pinned`` holds
one connection for ``accept``, ``confirm`` and ``wait_for_disk``, because
``WAITAOF`` waits for the writes of the connection that sends it. ``check_aof``
first makes sure this Redis can confirm them at all, so a Redis without AOF
refuses the upload before it is stored.
"""

import math
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal, cast

import redis
from django.conf import settings
from django_redis import get_redis_connection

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

PUSH_TOKEN_TTL_SECONDS = 90 * 24 * 60 * 60
# How long a claim holds a scan: the hard time limit, plus a minute for the
# worker to notice and record what happened.
CLAIM_GRACE_SECONDS = 60
# Expired photos whose bytes one accept releases, so the work stays bounded.
_PRUNE_LIMIT = 1000

_PENDING_TOTAL = "scan:pending:bytes"
_PENDING_SIZES = "scan:pending:sizes"
_PENDING_EXPIRY = "scan:pending:expiry"
_PENDING_KEYS = (_PENDING_TOTAL, _PENDING_SIZES, _PENDING_EXPIRY)


class ScanDeletedError(Exception):
    """The scan was deleted: its ID stays refused until the tombstone expires."""


class ScanConflictError(Exception):
    """A different photo was already uploaded under this scan ID."""


class ScanStoreFullError(Exception):
    """The photos not yet read already take up the pending-bytes cap."""


@dataclass(frozen=True)
class ScanRecord:
    status: ScanStatus
    captured_at: str
    # The receipt as JSON, once the scan is ready or needs review.
    receipt_json: str | None


@dataclass(frozen=True)
class Accepted:
    record: ScanRecord
    # False when this photo was already uploaded under this ID (a replay).
    created: bool
    # True when the scan needs a new message: new, or stuck (see ``lookup``).
    needs_message: bool


@dataclass(frozen=True)
class Held:
    """This message's own task holds the scan, and its claim has not ended.

    A delivery of the same message still waits for a worker child or reads the
    scan, or died while reading it; the claim's deadline settles which.
    """

    # Whole seconds until the claim's deadline.
    seconds_left: int


@dataclass(frozen=True)
class Claim:
    fence: str
    # How many times the scan was claimed, this claim included.
    attempts: int
    photo: bytes | None
    filename: str
    captured_at: str


# Every script but ``accept`` runs even when Redis is out of memory
# (``maxmemory`` reached under ``noeviction``): they write a few small fields,
# and ending a scan is what frees its photo. Without the flag Redis refuses the
# whole script, so a full Redis could not end the scans that would empty it.
# ``accept`` keeps the default and is refused, which makes it, with the
# pending-bytes cap, the one place a full Redis turns uploads away.
_ALLOW_OOM = "#!lua flags=allow-oom\n"

# Shared by the scripts below. ``now()`` is Redis's clock in milliseconds.
_LUA_HELPERS = """
local function now()
  local t = redis.call('TIME')
  return tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local function release_pending(total, sizes, expiry, member)
  local size = redis.call('HGET', sizes, member)
  if size then
    redis.call('HDEL', sizes, member)
    redis.call('ZREM', expiry, member)
    if redis.call('DECRBY', total, size) < 0 then
      redis.call('SET', total, 0)
    end
  end
end

local function record(key)
  return redis.call('HMGET', key, 'status', 'captured_at', 'result')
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
"""

# KEYS: state, photo, pending total, pending sizes, pending expiry.
# ARGV: member, digest, size, filename, captured_at, cap, ttl_ms,
#       requeue_after_ms, photo, prune_limit, captured_label ('' for none).
# Returns {outcome, needs_message, status, captured_at, result}.
_ACCEPT = "#!lua\n" + _LUA_HELPERS + """
local at = now()
local status = redis.call('HGET', KEYS[1], 'status')
if status == 'deleted' then
  return {'deleted'}
end
if status then
  if redis.call('HGET', KEYS[1], 'digest') ~= ARGV[2] then
    return {'conflict'}
  end
  local again = stuck(KEYS[1], at, tonumber(ARGV[8])) and 1 or 0
  local r = record(KEYS[1])
  return {'replay', again, r[1], r[2], r[3]}
end

local expired = redis.call(
  'ZRANGE', KEYS[5], '-inf', at, 'BYSCORE', 'LIMIT', 0, tonumber(ARGV[10]))
for _, member in ipairs(expired) do
  release_pending(KEYS[3], KEYS[4], KEYS[5], member)
end
local size = tonumber(ARGV[3])
if tonumber(redis.call('GET', KEYS[3]) or '0') + size > tonumber(ARGV[6]) then
  return {'full'}
end

local expires_at = at + tonumber(ARGV[7])
redis.call('SET', KEYS[2], ARGV[9], 'PXAT', expires_at)
redis.call('HSET', KEYS[1],
  'status', 'queued', 'digest', ARGV[2], 'size', size, 'filename', ARGV[4],
  'captured_at', ARGV[5], 'attempts', 0, 'created_ms', at)
if ARGV[11] ~= '' then
  redis.call('HSET', KEYS[1], 'captured_label', ARGV[11])
end
redis.call('PEXPIREAT', KEYS[1], expires_at)
redis.call('INCRBY', KEYS[3], size)
redis.call('HSET', KEYS[4], ARGV[1], size)
redis.call('ZADD', KEYS[5], expires_at, ARGV[1])
local r = record(KEYS[1])
return {'accepted', 1, r[1], r[2], r[3]}
"""

# KEYS: state. ARGV: requeue_after_ms.
# Returns {status, captured_at, result, needs_message}.
_LOOKUP = "#!lua flags=no-writes\n" + _LUA_HELPERS + """
local r = record(KEYS[1])
local again = stuck(KEYS[1], now(), tonumber(ARGV[1])) and 1 or 0
return {r[1], r[2], r[3], again}
"""

# KEYS: state. ARGV: '1' when a message for the scan was just published.
# Returns {status, captured_at, result}.
_CONFIRM = _ALLOW_OOM + _LUA_HELPERS + """
local status = redis.call('HGET', KEYS[1], 'status')
if not status or status == 'deleted' then
  return {status, false, false}
end
local at = now()
if ARGV[1] == '1' then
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
end
-- Always a write: WAITAOF on this connection then covers it and every write
-- before it, the published message included.
redis.call('HSET', KEYS[1], 'confirmed_ms', at)
return record(KEYS[1])
"""

# KEYS: state, photo. ARGV: task_id, fence, hold_ms.
# Returns {1, attempts, photo, filename, captured_at} for a claim,
# {0, 'held', ms_left} while this task holds the scan, and {0, status} when
# the scan is not waiting to be read.
_CLAIM = _ALLOW_OOM + _LUA_HELPERS + """
local f = redis.call('HMGET', KEYS[1], 'status', 'deadline_ms', 'task_id')
local at = now()
if f[1] == 'processing' and f[2] and at < tonumber(f[2]) then
  if f[3] == ARGV[1] then
    return {0, 'held', tonumber(f[2]) - at}
  end
  return {0, f[1]}
end
if f[1] ~= 'queued' and f[1] ~= 'processing' then
  return {0, f[1]}
end
local attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
redis.call('HSET', KEYS[1], 'status', 'processing', 'fence', ARGV[2],
  'task_id', ARGV[1], 'deadline_ms', at + tonumber(ARGV[3]), 'started_ms', at)
local photo = redis.call('GET', KEYS[2])
local meta = redis.call('HMGET', KEYS[1], 'filename', 'captured_at')
return {1, attempts, photo, meta[1], meta[2]}
"""

# KEYS: state. Returns {status, captured_at, result, captured_label} once for a
# finished scan, claiming its push, and nil when it is unknown, deleted, still
# going or its push was claimed already.
_CLAIM_PUSH = _ALLOW_OOM + _LUA_HELPERS + """
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'ready' and status ~= 'needs_review' and status ~= 'unreadable'
    and status ~= 'failed' then
  return false
end
if redis.call('HSETNX', KEYS[1], 'push_claimed_ms', now()) == 0 then
  return false
end
local r = record(KEYS[1])
r[4] = redis.call('HGET', KEYS[1], 'captured_label')
return r
"""

# KEYS: state. ARGV: fence. Returns 1 when the scan went back to the queue.
_RELEASE = _ALLOW_OOM + _LUA_HELPERS + """
local f = redis.call('HMGET', KEYS[1], 'status', 'fence')
if f[1] ~= 'processing' or f[2] ~= ARGV[1] then
  return 0
end
redis.call('HSET', KEYS[1], 'status', 'queued', 'enqueued_ms', now())
redis.call('HDEL', KEYS[1], 'fence', 'deadline_ms', 'task_id')
return 1
"""

# KEYS: state, photo, pending total, pending sizes, pending expiry.
# ARGV: member, fence, status, result ('' for none), ttl_ms.
# Returns 1 when the outcome was recorded, now or by an earlier call with the
# same fence (a commit tried again after its reply was lost).
_COMMIT = _ALLOW_OOM + _LUA_HELPERS + """
local f = redis.call('HMGET', KEYS[1], 'status', 'fence', 'committed_fence')
if f[3] == ARGV[2] then
  return 1
end
if f[1] ~= 'processing' or f[2] ~= ARGV[2] then
  return 0
end
redis.call('HSET', KEYS[1], 'status', ARGV[3], 'finished_ms', now(),
  'committed_fence', ARGV[2])
if ARGV[4] ~= '' then
  redis.call('HSET', KEYS[1], 'result', ARGV[4])
end
redis.call('HDEL', KEYS[1], 'fence', 'deadline_ms', 'task_id')
redis.call('DEL', KEYS[2])
release_pending(KEYS[3], KEYS[4], KEYS[5], ARGV[1])
redis.call('PEXPIRE', KEYS[1], ARGV[5])
return 1
"""

# KEYS: state, photo, pending total, pending sizes, pending expiry.
# ARGV: member, ttl_ms.
_DELETE = _ALLOW_OOM + _LUA_HELPERS + """
redis.call('DEL', KEYS[1], KEYS[2])
release_pending(KEYS[3], KEYS[4], KEYS[5], ARGV[1])
redis.call('HSET', KEYS[1], 'status', 'deleted', 'deleted_ms', now())
redis.call('PEXPIRE', KEYS[1], ARGV[2])
return 1
"""

# KEYS: push token. ARGV: token. Deletes the token only if it is still this one.
_DELETE_IF_UNCHANGED = _ALLOW_OOM + """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _connection() -> redis.Redis:
    return cast(redis.Redis, get_redis_connection("default"))


@contextmanager
def pinned() -> Iterator[redis.Redis]:
    """One connection of the cache's pool, held until the block ends."""
    client = redis.Redis(
        connection_pool=_connection().connection_pool, single_connection_client=True
    )
    try:
        yield client
    finally:
        client.close()


def _state_key(owner: str, scan_id: str) -> str:
    return f"scan:{owner}:{scan_id}"


def _photo_key(owner: str, scan_id: str) -> str:
    return f"scan:{owner}:{scan_id}:photo"


def _member(owner: str, scan_id: str) -> str:
    return f"{owner}:{scan_id}"


def _push_token_key(owner: str) -> str:
    return f"push-token:{owner}"


def _run(
    client: redis.Redis,
    script: str,
    keys: Sequence[str],
    args: Sequence[str | int | bytes],
) -> object:
    return client.register_script(script)(keys=list(keys), args=list(args))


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


def accept(
    client: redis.Redis,
    owner: str,
    scan_id: str,
    *,
    photo: bytes,
    digest: str,
    filename: str,
    captured_at: str,
    captured_label: str | None = None,
) -> Accepted:
    """Store a new scan, or recognise a replay of one.

    ``captured_label`` is the capture time as the phone shows it, for the push;
    a replay keeps the one the scan was first stored with.

    Raises ``ScanDeletedError``, ``ScanConflictError`` (another photo under
    this ID) or ``ScanStoreFullError`` (the pending-bytes cap is reached).
    """
    reply = _reply(
        _run(
            client,
            _ACCEPT,
            (_state_key(owner, scan_id), _photo_key(owner, scan_id), *_PENDING_KEYS),
            (
                _member(owner, scan_id),
                digest,
                len(photo),
                filename,
                captured_at,
                settings.SCAN_PENDING_BYTES_MAX,
                settings.SCAN_RESULT_TTL * 1000,
                settings.SCAN_REQUEUE_AFTER * 1000,
                photo,
                _PRUNE_LIMIT,
                captured_label or "",
            ),
        )
    )
    outcome = _text(reply[0])
    if outcome == "deleted":
        raise ScanDeletedError
    if outcome == "conflict":
        raise ScanConflictError
    if outcome == "full":
        raise ScanStoreFullError
    return Accepted(
        record=_record(*reply[2:5]),
        created=outcome == "accepted",
        needs_message=reply[1] == 1,
    )


def lookup(client: redis.Redis, owner: str, scan_id: str) -> tuple[ScanRecord, bool]:
    """A scan and whether it needs a new message, because it is stuck.

    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    status, captured_at, result, stuck = _reply(
        _run(
            client,
            _LOOKUP,
            (_state_key(owner, scan_id),),
            (settings.SCAN_REQUEUE_AFTER * 1000,),
        )
    )
    if status is None:
        raise KeyError(scan_id)
    return _record(status, captured_at, result), stuck == 1


def confirm(
    client: redis.Redis, owner: str, scan_id: str, *, published: bool
) -> ScanRecord:
    """Record that a message was published, and write once for ``wait_for_disk``.

    A stuck ``processing`` scan goes back to ``queued`` for the new message.
    Raises ``KeyError`` for an unknown or expired scan and ``ScanDeletedError``
    for a deleted one.
    """
    reply = _reply(
        _run(
            client,
            _CONFIRM,
            (_state_key(owner, scan_id),),
            ("1" if published else "0",),
        )
    )
    status, captured_at, result = reply
    if status is None:
        raise KeyError(scan_id)
    return _record(status, captured_at, result)


def check_aof(client: redis.Redis) -> None:
    """Raise ``redis.ResponseError`` unless this Redis can confirm writes on disk.

    ``WAITAOF`` fails at once on a Redis without AOF, or one older than 7.2 (an
    unknown command), so an upload is refused before anything is stored. Only
    the error matters: no write of the upload comes before it, so its count
    says nothing, and the shortest timeout (0 would wait forever) bounds it.
    """
    client.waitaof(1, 0, 1)


def wait_for_disk(client: redis.Redis) -> bool:
    """Whether this connection's writes reached the local AOF on disk in time.

    Raises ``redis.ResponseError`` when Redis runs without AOF.
    """
    local, _replicas = client.waitaof(1, 0, settings.SCAN_WAITAOF_TIMEOUT_MS)
    return bool(local >= 1)


def claim(owner: str, scan_id: str, *, task_id: str, fence: str) -> Claim | Held | None:
    """Take a scan for reading.

    ``Held`` while this task's own claim lasts (look again after it), and None
    when the scan is not waiting to be read.
    """
    hold_ms = (settings.CELERY_TASK_TIME_LIMIT + CLAIM_GRACE_SECONDS) * 1000
    reply = _reply(
        _run(
            _connection(),
            _CLAIM,
            (_state_key(owner, scan_id), _photo_key(owner, scan_id)),
            (task_id, fence, hold_ms),
        )
    )
    if reply[0] != 1:
        if _text(reply[1]) == "held":
            return Held(seconds_left=math.ceil(cast(int, reply[2]) / 1000))
        return None
    _, attempts, photo, filename, captured_at = reply
    return Claim(
        fence=fence,
        attempts=cast(int, attempts),
        photo=cast(bytes | None, photo),
        filename=_text(filename),
        captured_at=_text(captured_at),
    )


def release(owner: str, scan_id: str, *, fence: str) -> bool:
    """Put a claimed scan back in the queue; False when the claim was lost."""
    return _run(_connection(), _RELEASE, (_state_key(owner, scan_id),), (fence,)) == 1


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
            _connection(),
            _COMMIT,
            (_state_key(owner, scan_id), _photo_key(owner, scan_id), *_PENDING_KEYS),
            (
                _member(owner, scan_id),
                fence,
                status,
                receipt_json or "",
                settings.SCAN_RESULT_TTL * 1000,
            ),
        )
        == 1
    )


def delete(owner: str, scan_id: str) -> None:
    """Leave a tombstone in place of the scan, and drop its photo and result."""
    _run(
        _connection(),
        _DELETE,
        (_state_key(owner, scan_id), _photo_key(owner, scan_id), *_PENDING_KEYS),
        (_member(owner, scan_id), settings.SCAN_RESULT_TTL * 1000),
    )


@dataclass(frozen=True)
class FinishedScan:
    status: FinishedStatus
    captured_at: str
    receipt_json: str | None
    # The capture time as the phone shows it, when it sent one with the photo.
    captured_label: str | None = None


def claim_push(owner: str, scan_id: str) -> FinishedScan | None:
    """The finished scan, once: its push is claimed for the caller to send.

    None when the scan is unknown, deleted or still going, or another message
    claimed its push already, so a duplicate message sends nothing.
    """
    reply = _run(_connection(), _CLAIM_PUSH, (_state_key(owner, scan_id),), ())
    if reply is None:
        return None
    status, captured_at, result, label = _reply(reply)
    record = _record(status, captured_at, result)
    return FinishedScan(
        status=cast(FinishedStatus, record.status),
        captured_at=record.captured_at,
        receipt_json=record.receipt_json,
        captured_label=None if label is None else _text(label),
    )


def release_push(owner: str, scan_id: str) -> None:
    """Give a claimed push back, so the message's retry can claim it again."""
    _connection().hdel(_state_key(owner, scan_id), "push_claimed_ms")


def set_push_token(owner: str, token: str) -> None:
    _connection().set(_push_token_key(owner), token, ex=PUSH_TOKEN_TTL_SECONDS)


def push_token(owner: str) -> str | None:
    token = _connection().get(_push_token_key(owner))
    return None if token is None else _text(token)


def forget_push_token(owner: str, token: str | None = None) -> None:
    """Forget the owner's push token; with ``token``, only while it is that one."""
    if token is None:
        _connection().delete(_push_token_key(owner))
    else:
        _run(_connection(), _DELETE_IF_UNCHANGED, (_push_token_key(owner),), (token,))
