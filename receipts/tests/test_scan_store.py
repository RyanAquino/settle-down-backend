"""The scan store: its Python side with Redis mocked, then its scripts on a real Redis.

The mocked tests pin how replies are read and which keys and arguments each
script gets. The tests marked ``redis`` run the Lua scripts themselves:
accepting, replays, conflicts, tombstones, the pending-bytes cap, fencing,
lazy requeueing and ``WAITAOF`` (see ``conftest.py`` for the Redis they need).
"""

import time
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import redis
from django.test import override_settings

from receipts import scan_store
from receipts.scan_store import (
    PUSH_TOKEN_TTL_SECONDS,
    Accepted,
    Claim,
    FinishedScan,
    Held,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    ScanStoreFullError,
)

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
OTHER_OWNER = "3b4c5d6e-7f80-4912-a3b4-c5d6e7f80912"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"
STATE = f"scan:{OWNER}:{SCAN_ID}"
PHOTO = f"scan:{OWNER}:{SCAN_ID}:photo"
PENDING = ("scan:pending:bytes", "scan:pending:sizes", "scan:pending:expiry")
MEMBER = f"{OWNER}:{SCAN_ID}"


class ScriptedRedis:
    """A Redis client whose Lua scripts answer with canned replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.connection_pool = MagicMock(name="pool")

    def register_script(self, source):
        def run(keys, args):
            self.calls.append((source, keys, args))
            return self.replies.pop(0)

        return run


def _client(*replies: object) -> Any:
    """A scripted client, typed loosely so it can stand in for ``redis.Redis``."""
    return ScriptedRedis(*replies)


@pytest.fixture
def scripted():
    """Answers the next scripts in order; ``scripted(*replies)``."""
    with patch("receipts.scan_store.get_redis_connection") as connection:

        def answer(*replies):
            client = ScriptedRedis(*replies)
            connection.return_value = client
            return client

        yield answer


class TestPinned:
    def test_holds_one_connection_of_the_cache_pool_until_the_block_ends(
        self, scripted
    ):
        cache = scripted()
        with (
            patch("receipts.scan_store.redis.Redis") as client_class,
            scan_store.pinned() as client,
        ):
            assert client is client_class.return_value
            client.close.assert_not_called()

        client_class.assert_called_once_with(
            connection_pool=cache.connection_pool, single_connection_client=True
        )
        client.close.assert_called_once_with()

    def test_releases_the_connection_when_the_block_fails(self, scripted):
        scripted()
        with (
            patch("receipts.scan_store.redis.Redis") as client_class,
            pytest.raises(RuntimeError),
            scan_store.pinned(),
        ):
            raise RuntimeError

        client_class.return_value.close.assert_called_once_with()


def _accept(client, photo=b"jpeg-bytes", digest="digest-1"):
    return scan_store.accept(
        client,
        OWNER,
        SCAN_ID,
        photo=photo,
        digest=digest,
        filename="receipt.jpg",
        captured_at=CAPTURED_AT,
    )


class TestAcceptReplies:
    @override_settings(
        SCAN_PENDING_BYTES_MAX=1000, SCAN_RESULT_TTL=60, SCAN_REQUEUE_AFTER=600
    )
    def test_a_new_scan(self):
        client = _client([b"accepted", 1, b"queued", CAPTURED_AT.encode(), None])

        accepted = _accept(client)

        assert accepted == Accepted(
            record=ScanRecord(
                status="queued", captured_at=CAPTURED_AT, receipt_json=None
            ),
            created=True,
            needs_message=True,
        )
        ((source, keys, args),) = client.calls
        assert source is scan_store._ACCEPT
        assert keys == [STATE, PHOTO, *PENDING]
        assert args == [
            MEMBER,
            "digest-1",
            len(b"jpeg-bytes"),
            "receipt.jpg",
            CAPTURED_AT,
            1000,
            60_000,
            600_000,
            b"jpeg-bytes",
            1000,
            "",
        ]

    def test_a_new_scan_keeps_how_the_phone_shows_its_capture_time(self):
        client = _client([b"accepted", 1, b"queued", CAPTURED_AT.encode(), None])

        scan_store.accept(
            client,
            OWNER,
            SCAN_ID,
            photo=b"jpeg-bytes",
            digest="digest-1",
            filename="receipt.jpg",
            captured_at=CAPTURED_AT,
            captured_label="7:05 PM",
        )

        ((_, _, args),) = client.calls
        assert args[-1] == "7:05 PM"

    def test_a_replay(self):
        client = _client(
            [b"replay", 0, b"ready", CAPTURED_AT.encode(), b'{"en_shop_name": "X"}']
        )

        accepted = _accept(client)

        assert accepted == Accepted(
            record=ScanRecord(
                status="ready",
                captured_at=CAPTURED_AT,
                receipt_json='{"en_shop_name": "X"}',
            ),
            created=False,
            needs_message=False,
        )

    @pytest.mark.parametrize(
        ("reply", "error"),
        [
            ([b"deleted"], ScanDeletedError),
            ([b"conflict"], ScanConflictError),
            ([b"full"], ScanStoreFullError),
        ],
    )
    def test_refusals(self, reply, error):
        with pytest.raises(error):
            _accept(_client(reply))

    def test_an_unknown_status_is_an_error(self):
        client = _client([b"replay", 0, b"archived", CAPTURED_AT.encode(), None])

        with pytest.raises(ValueError, match="archived"):
            _accept(client)


class TestLookupAndConfirmReplies:
    @override_settings(SCAN_REQUEUE_AFTER=600)
    def test_lookup(self):
        client = _client([b"queued", CAPTURED_AT.encode(), None, 1])

        record, stuck = scan_store.lookup(client, OWNER, SCAN_ID)

        assert record == ScanRecord("queued", CAPTURED_AT, None)
        assert stuck is True
        ((source, keys, args),) = client.calls
        assert source is scan_store._LOOKUP
        assert (keys, args) == ([STATE], [600_000])

    def test_lookup_of_an_unknown_scan(self):
        with pytest.raises(KeyError):
            scan_store.lookup(_client([None, None, None, 0]), OWNER, SCAN_ID)

    def test_lookup_of_a_deleted_scan(self):
        with pytest.raises(ScanDeletedError):
            scan_store.lookup(_client([b"deleted", None, None, 0]), OWNER, SCAN_ID)

    @pytest.mark.parametrize(("published", "flag"), [(True, "1"), (False, "0")])
    def test_confirm(self, published, flag):
        client = _client([b"processing", CAPTURED_AT.encode(), None])

        record = scan_store.confirm(client, OWNER, SCAN_ID, published=published)

        assert record == ScanRecord("processing", CAPTURED_AT, None)
        ((source, keys, args),) = client.calls
        assert source is scan_store._CONFIRM
        assert (keys, args) == ([STATE], [flag])

    def test_confirm_of_a_scan_that_expired(self):
        with pytest.raises(KeyError):
            scan_store.confirm(
                _client([None, None, None]), OWNER, SCAN_ID, published=True
            )

    def test_confirm_of_a_deleted_scan(self):
        with pytest.raises(ScanDeletedError):
            scan_store.confirm(
                _client([b"deleted", None, None]), OWNER, SCAN_ID, published=True
            )


class TestWaitForDisk:
    @override_settings(SCAN_WAITAOF_TIMEOUT_MS=2000)
    @pytest.mark.parametrize(("reply", "on_disk"), [([1, 0], True), ([0, 0], False)])
    def test_asks_for_the_local_fsync_only(self, reply, on_disk):
        client = MagicMock()
        client.waitaof.return_value = reply

        assert scan_store.wait_for_disk(client) is on_disk
        client.waitaof.assert_called_once_with(1, 0, 2000)


class TestCheckAof:
    def test_asks_redis_to_wait_for_nothing_on_disk(self):
        """An error is all it is for: no write of the upload came before it."""
        client = MagicMock()
        client.waitaof.return_value = [0, 0]

        scan_store.check_aof(client)

        client.waitaof.assert_called_once_with(1, 0, 1)

    def test_a_redis_that_cannot_says_so(self):
        client = MagicMock()
        client.waitaof.side_effect = redis.ResponseError("appendonly is disabled")

        with pytest.raises(redis.ResponseError):
            scan_store.check_aof(client)


class TestWorkerReplies:
    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_claim(self, scripted):
        client = scripted([1, 2, b"jpeg-bytes", b"receipt.jpg", CAPTURED_AT.encode()])

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert claim == Claim(
            fence="fence-1",
            attempts=2,
            photo=b"jpeg-bytes",
            filename="receipt.jpg",
            captured_at=CAPTURED_AT,
        )
        ((source, keys, args),) = client.calls
        assert source is scan_store._CLAIM
        assert keys == [STATE, PHOTO]
        # Held for the hard time limit plus a minute.
        assert args == ["task-1", "fence-1", 360_000]

    @pytest.mark.parametrize("reply", [[0, b"processing"], [0, b"ready"], [0, None]])
    def test_a_scan_that_is_not_waiting(self, scripted, reply):
        scripted(reply)

        assert scan_store.claim(OWNER, SCAN_ID, task_id="t", fence="f") is None

    @pytest.mark.parametrize(
        ("ms_left", "seconds_left"), [(359_001, 360), (360_000, 360), (1, 1)]
    )
    def test_a_scan_this_task_already_holds(self, scripted, ms_left, seconds_left):
        scripted([0, b"held", ms_left])

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="t", fence="f")

        assert claim == Held(seconds_left=seconds_left)

    @pytest.mark.parametrize(("reply", "released"), [(1, True), (0, False)])
    def test_release(self, scripted, reply, released):
        client = scripted(reply)

        assert scan_store.release(OWNER, SCAN_ID, fence="fence-1") is released
        ((source, keys, args),) = client.calls
        assert source is scan_store._RELEASE
        assert (keys, args) == ([STATE], ["fence-1"])

    @override_settings(SCAN_RESULT_TTL=60)
    @pytest.mark.parametrize(
        ("receipt_json", "sent"), [('{"a": 1}', '{"a": 1}'), (None, "")]
    )
    @pytest.mark.parametrize(("reply", "committed"), [(1, True), (0, False)])
    def test_commit(self, scripted, receipt_json, sent, reply, committed):
        client = scripted(reply)

        assert (
            scan_store.commit(
                OWNER,
                SCAN_ID,
                fence="fence-1",
                status="ready",
                receipt_json=receipt_json,
            )
            is committed
        )
        ((source, keys, args),) = client.calls
        assert source is scan_store._COMMIT
        assert keys == [STATE, PHOTO, *PENDING]
        assert args == [MEMBER, "fence-1", "ready", sent, 60_000]

    @override_settings(SCAN_RESULT_TTL=60)
    def test_delete(self, scripted):
        client = scripted(1)

        scan_store.delete(OWNER, SCAN_ID)

        ((source, keys, args),) = client.calls
        assert source is scan_store._DELETE
        assert keys == [STATE, PHOTO, *PENDING]
        assert args == [MEMBER, 60_000]

    @pytest.mark.parametrize(
        ("reply", "finished"),
        [
            (
                [b"ready", CAPTURED_AT.encode(), b"{}", b"7:05 PM"],
                FinishedScan("ready", CAPTURED_AT, "{}", "7:05 PM"),
            ),
            # Uploaded without the phone's time, or before it was kept.
            (
                [b"failed", CAPTURED_AT.encode(), None, None],
                FinishedScan("failed", CAPTURED_AT, None),
            ),
            # Unknown, deleted, still going, or its push already claimed.
            (None, None),
        ],
    )
    def test_claim_push(self, scripted, reply, finished):
        client = scripted(reply)

        assert scan_store.claim_push(OWNER, SCAN_ID) == finished
        ((source, keys, args),) = client.calls
        assert source is scan_store._CLAIM_PUSH
        assert (keys, args) == ([STATE], [])

    def test_release_push(self):
        client = MagicMock()
        with patch("receipts.scan_store.get_redis_connection", return_value=client):
            scan_store.release_push(OWNER, SCAN_ID)

        client.hdel.assert_called_once_with(STATE, "push_claimed_ms")


class TestPushTokenCommands:
    def test_set_get_and_forget(self):
        client = MagicMock()
        client.get.return_value = b"ExponentPushToken[a]"
        with patch("receipts.scan_store.get_redis_connection", return_value=client):
            scan_store.set_push_token(OWNER, "ExponentPushToken[a]")
            token = scan_store.push_token(OWNER)
            scan_store.forget_push_token(OWNER)

        client.set.assert_called_once_with(
            f"push-token:{OWNER}", "ExponentPushToken[a]", ex=PUSH_TOKEN_TTL_SECONDS
        )
        assert token == "ExponentPushToken[a]"
        client.delete.assert_called_once_with(f"push-token:{OWNER}")

    def test_no_token(self):
        client = MagicMock()
        client.get.return_value = None
        with patch("receipts.scan_store.get_redis_connection", return_value=client):
            assert scan_store.push_token(OWNER) is None

    def test_forget_only_while_unchanged(self, scripted):
        client = scripted(1)

        scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        ((source, keys, args),) = client.calls
        assert source is scan_store._DELETE_IF_UNCHANGED
        assert (keys, args) == ([f"push-token:{OWNER}"], ["ExponentPushToken[a]"])


# Against a real Redis.


def _accept_real(owner=OWNER, scan_id=SCAN_ID, photo=b"jpeg-bytes", label=None):
    with scan_store.pinned() as client:
        return scan_store.accept(
            client,
            owner,
            scan_id,
            photo=photo,
            digest=f"digest-of-{photo!r}",
            filename="receipt.jpg",
            captured_at=CAPTURED_AT,
            captured_label=label,
        )


def _confirm_real(owner=OWNER, scan_id=SCAN_ID, published=True):
    with scan_store.pinned() as client:
        return scan_store.confirm(client, owner, scan_id, published=published)


def _lookup_real(owner=OWNER, scan_id=SCAN_ID):
    with scan_store.pinned() as client:
        return scan_store.lookup(client, owner, scan_id)


def _pending(redis_db):
    return (
        int(redis_db.get("scan:pending:bytes") or 0),
        redis_db.hgetall("scan:pending:sizes"),
    )


@pytest.mark.redis
class TestAcceptOnRedis:
    @override_settings(SCAN_RESULT_TTL=7 * 24 * 60 * 60)
    def test_a_new_scan_is_queued_with_its_photo(self, redis_db):
        accepted = _accept_real()

        assert accepted.created is True
        assert accepted.needs_message is True
        assert accepted.record == ScanRecord("queued", CAPTURED_AT, None)
        assert redis_db.get(PHOTO) == b"jpeg-bytes"
        state = redis_db.hgetall(STATE)
        assert state[b"status"] == b"queued"
        assert state[b"captured_at"] == CAPTURED_AT.encode()
        assert state[b"filename"] == b"receipt.jpg"
        # A phone that sent no capture time label gets no field for it.
        assert b"captured_label" not in state
        # The photo and the scan expire together, after 7 days.
        assert redis_db.pexpiretime(PHOTO) == redis_db.pexpiretime(STATE)
        assert 0 < redis_db.ttl(STATE) <= 7 * 24 * 60 * 60
        assert _pending(redis_db) == (10, {MEMBER.encode(): b"10"})

    def test_the_same_photo_again_is_a_replay(self, redis_db):
        _accept_real()
        _confirm_real()

        replay = _accept_real()

        assert replay.created is False
        assert replay.needs_message is False
        assert replay.record.status == "queued"
        # Counted once.
        assert _pending(redis_db)[0] == 10

    def test_a_replay_of_a_scan_never_queued_asks_for_a_message(self, redis_db):
        _accept_real()  # the publish failed: never confirmed

        replay = _accept_real()

        assert replay.created is False
        assert replay.needs_message is True

    def test_a_different_photo_under_a_known_id_conflicts(self, redis_db):
        _accept_real()

        with pytest.raises(ScanConflictError):
            _accept_real(photo=b"other-bytes")

        assert redis_db.get(PHOTO) == b"jpeg-bytes"

    def test_a_deleted_scan_stays_deleted(self, redis_db):
        _accept_real()
        scan_store.delete(OWNER, SCAN_ID)

        with pytest.raises(ScanDeletedError):
            _accept_real()

    def test_another_owners_scan_is_not_found(self, redis_db):
        _accept_real()

        with pytest.raises(KeyError):
            _lookup_real(owner=OTHER_OWNER)
        # The same ID is a separate scan for another owner.
        assert _accept_real(owner=OTHER_OWNER, photo=b"other-bytes").created is True

    @override_settings(SCAN_PENDING_BYTES_MAX=15)
    def test_the_pending_bytes_cap_refuses_until_a_scan_ends(self, redis_db):
        _accept_real(scan_id="scan-1")

        with pytest.raises(ScanStoreFullError):
            _accept_real(scan_id="scan-2", photo=b"more-bytes")
        assert redis_db.exists(f"scan:{OWNER}:scan-2") == 0

        claim = scan_store.claim(OWNER, "scan-1", task_id="t", fence="f")
        assert claim is not None
        assert scan_store.commit(
            OWNER, "scan-1", fence="f", status="failed", receipt_json=None
        )
        assert _accept_real(scan_id="scan-2", photo=b"more-bytes").created is True

    @override_settings(SCAN_PENDING_BYTES_MAX=15)
    def test_a_deleted_scan_releases_its_pending_bytes(self, redis_db):
        _accept_real(scan_id="scan-1")
        scan_store.delete(OWNER, "scan-1")

        assert _pending(redis_db) == (0, {})
        assert _accept_real(scan_id="scan-2", photo=b"more-bytes").created is True

    def test_a_photo_that_expired_releases_its_pending_bytes(self, redis_db):
        with override_settings(SCAN_RESULT_TTL=1):
            _accept_real(scan_id="scan-1")
        assert _pending(redis_db)[0] == 10

        time.sleep(1.05)
        assert redis_db.exists(f"scan:{OWNER}:scan-1:photo") == 0
        with override_settings(SCAN_PENDING_BYTES_MAX=15):
            assert _accept_real(scan_id="scan-2", photo=b"more-bytes").created

        assert _pending(redis_db) == (10, {f"{OWNER}:scan-2".encode(): b"10"})
        assert redis_db.zcard("scan:pending:expiry") == 1


@pytest.mark.redis
class TestWaitForDiskOnRedis:
    def test_a_redis_with_aof_passes_the_check(self, aof_redis):
        with scan_store.pinned() as client:
            scan_store.check_aof(client)

    def test_the_accepted_writes_reach_the_aof(self, aof_redis):
        with scan_store.pinned() as client:
            scan_store.accept(
                client,
                OWNER,
                SCAN_ID,
                photo=b"jpeg-bytes",
                digest="d",
                filename="receipt.jpg",
                captured_at=CAPTURED_AT,
            )
            scan_store.confirm(client, OWNER, SCAN_ID, published=True)

            assert scan_store.wait_for_disk(client) is True


def _claim(task_id="task-1", fence="fence-1"):
    return scan_store.claim(OWNER, SCAN_ID, task_id=task_id, fence=fence)


@pytest.mark.redis
class TestFencingOnRedis:
    def test_a_claim_takes_the_scan_once(self, redis_db):
        _accept_real()
        _confirm_real()

        claim = _claim()

        assert claim == Claim(
            fence="fence-1",
            attempts=1,
            photo=b"jpeg-bytes",
            filename="receipt.jpg",
            captured_at=CAPTURED_AT,
        )
        assert _lookup_real()[0].status == "processing"
        # A duplicate message finds it taken.
        assert _claim(task_id="task-2", fence="fence-2") is None

    def test_an_unknown_scan_cannot_be_claimed(self, redis_db):
        assert _claim() is None

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_redelivered_copy_never_takes_a_live_claim(self, redis_db):
        """The same task ID: a copy the visibility timeout put back while the
        first delivery still waited for a child or ran, or one whose worker
        died. It looks again once the claim's deadline passes."""
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")

        copy = _claim(task_id="task-1", fence="fence-2")

        assert isinstance(copy, Held)
        # The hard time limit plus a minute, less the time this test took.
        assert 355 <= copy.seconds_left <= 360
        state = redis_db.hgetall(STATE)
        assert (state[b"fence"], state[b"attempts"]) == (b"fence-1", b"1")
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
        )
        # Looking again, the copy finds the scan finished.
        assert _claim(task_id="task-1", fence="fence-3") is None

    def test_only_the_current_claim_commits(self, redis_db):
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")
        # The worker died and the claim's deadline passed: the redelivered
        # message (the same task ID) takes the scan back.
        redis_db.hset(STATE, "deadline_ms", 1)
        retaken = _claim(task_id="task-1", fence="fence-2")
        assert retaken is not None
        assert retaken.attempts == 2

        stale = scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json='{"a": 1}'
        )
        current = scan_store.commit(
            OWNER, SCAN_ID, fence="fence-2", status="ready", receipt_json='{"a": 2}'
        )

        assert (stale, current) == (False, True)
        record, stuck = _lookup_real()
        assert record == ScanRecord("ready", CAPTURED_AT, '{"a": 2}')
        assert stuck is False
        # The photo and its pending bytes go with the commit.
        assert redis_db.exists(PHOTO) == 0
        assert _pending(redis_db) == (0, {})
        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
            )
            is False
        )

    def test_a_commit_tried_again_is_acknowledged_and_changes_nothing(self, redis_db):
        """Its first reply was lost: the worker still queues the push."""
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json='{"a": 1}'
        )

        again = scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json='{"a": 1}'
        )

        assert again is True
        assert _lookup_real() == (
            ScanRecord("ready", CAPTURED_AT, '{"a": 1}'),
            False,
        )
        assert _pending(redis_db) == (0, {})

    def test_a_commit_tried_again_after_the_phone_deleted_the_scan_loses(
        self, redis_db
    ):
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
        )
        scan_store.delete(OWNER, SCAN_ID)

        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )
            is False
        )
        with pytest.raises(ScanDeletedError):
            _lookup_real()

    @override_settings(SCAN_RESULT_TTL=60)
    def test_a_result_lives_for_the_result_ttl_from_its_commit(self, redis_db):
        _accept_real()
        _claim()
        scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="unreadable", receipt_json=None
        )

        assert 55 < redis_db.ttl(STATE) <= 60
        assert redis_db.hget(STATE, "result") is None

    def test_a_delete_during_processing_wins(self, redis_db):
        _accept_real()
        _claim()

        scan_store.delete(OWNER, SCAN_ID)

        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )
            is False
        )
        with pytest.raises(ScanDeletedError):
            _lookup_real()
        assert redis_db.exists(PHOTO) == 0
        assert _pending(redis_db) == (0, {})
        assert scan_store.claim_push(OWNER, SCAN_ID) is None

    def test_a_release_puts_the_scan_back_for_its_retry(self, redis_db):
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")

        assert scan_store.release(OWNER, SCAN_ID, fence="other") is False
        assert scan_store.release(OWNER, SCAN_ID, fence="fence-1") is True

        record, stuck = _lookup_real()
        assert (record.status, stuck) == ("queued", False)
        # The retry keeps its task ID and claims it again.
        again = _claim(task_id="task-1", fence="fence-2")
        assert again is not None
        assert again.attempts == 2

    def test_a_claim_past_its_deadline_can_be_taken_by_another_message(self, redis_db):
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")
        redis_db.hset(STATE, "deadline_ms", 1)

        taken = _claim(task_id="task-9", fence="fence-9")

        assert taken is not None
        assert taken.attempts == 2


@pytest.mark.redis
class TestRequeueOnRedis:
    def test_a_scan_never_queued_is_stuck(self, redis_db):
        _accept_real()

        assert _lookup_real()[1] is True

    def test_a_queued_scan_is_stuck_after_the_requeue_delay(self, redis_db):
        _accept_real()
        _confirm_real()
        assert _lookup_real()[1] is False

        with override_settings(SCAN_REQUEUE_AFTER=0):
            assert _lookup_real()[1] is True

    def test_a_scan_processing_past_its_deadline_goes_back_to_the_queue(self, redis_db):
        _accept_real()
        _claim(task_id="task-1", fence="fence-1")
        assert _lookup_real()[1] is False
        redis_db.hset(STATE, "deadline_ms", 1)
        assert _lookup_real()[1] is True

        record = _confirm_real(published=True)

        assert record.status == "queued"
        assert _lookup_real()[1] is False
        # The claim it lost can no longer commit.
        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )
            is False
        )

    def test_confirming_a_live_claim_leaves_it_alone(self, redis_db):
        _accept_real()
        _claim()

        record = _confirm_real(published=True)

        assert record.status == "processing"
        assert redis_db.hget(STATE, "fence") == b"fence-1"

    def test_a_finished_scan_is_never_stuck(self, redis_db):
        _accept_real()
        _claim()
        scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
        )

        with override_settings(SCAN_REQUEUE_AFTER=0):
            assert _lookup_real() == (ScanRecord("failed", CAPTURED_AT, None), False)
            replay = _accept_real()
        assert (replay.record.status, replay.needs_message) == ("failed", False)

    def test_confirming_a_deleted_or_unknown_scan(self, redis_db):
        with pytest.raises(KeyError):
            _confirm_real()
        scan_store.delete(OWNER, SCAN_ID)
        with pytest.raises(ScanDeletedError):
            _confirm_real()


@pytest.mark.redis
class TestPushClaimOnRedis:
    def test_a_finished_scan_gives_its_push_once(self, redis_db):
        """A duplicate notify message (a redelivered copy) sends nothing."""
        _accept_real()
        _claim()
        scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json='{"a": 1}'
        )
        finished = FinishedScan("ready", CAPTURED_AT, '{"a": 1}')

        assert scan_store.claim_push(OWNER, SCAN_ID) == finished
        assert scan_store.claim_push(OWNER, SCAN_ID) is None

        # A push Expo could not take yet is released for its retry.
        scan_store.release_push(OWNER, SCAN_ID)
        assert scan_store.claim_push(OWNER, SCAN_ID) == finished

    def test_the_push_claim_carries_how_the_phone_shows_the_time(self, redis_db):
        _accept_real(label="7:05 PM")
        # A replay keeps the label the scan was first stored with.
        _accept_real(label="19:05")
        _claim()
        scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
        )

        assert scan_store.claim_push(OWNER, SCAN_ID) == FinishedScan(
            "failed", CAPTURED_AT, None, "7:05 PM"
        )

    def test_a_scan_still_going_unknown_or_deleted_gives_no_push(self, redis_db):
        assert scan_store.claim_push(OWNER, SCAN_ID) is None
        _accept_real()
        assert scan_store.claim_push(OWNER, SCAN_ID) is None
        _claim()
        assert scan_store.claim_push(OWNER, SCAN_ID) is None
        scan_store.delete(OWNER, SCAN_ID)
        assert scan_store.claim_push(OWNER, SCAN_ID) is None

        scan_store.release_push(OWNER, SCAN_ID)
        assert redis_db.hgetall(STATE).keys() == {b"status", b"deleted_ms"}


@pytest.mark.redis
class TestDeleteAndTokensOnRedis:
    @override_settings(SCAN_RESULT_TTL=60)
    def test_deleting_an_unknown_scan_leaves_a_tombstone(self, redis_db):
        scan_store.delete(OWNER, SCAN_ID)

        assert redis_db.hget(STATE, "status") == b"deleted"
        assert 55 < redis_db.ttl(STATE) <= 60
        with pytest.raises(ScanDeletedError):
            _accept_real()

    def test_a_push_token_is_kept_for_90_days(self, redis_db):
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        assert scan_store.push_token(OWNER) == "ExponentPushToken[a]"
        assert redis_db.ttl(f"push-token:{OWNER}") > 89 * 24 * 60 * 60

    def test_a_dead_token_is_forgotten_only_while_unchanged(self, redis_db):
        scan_store.set_push_token(OWNER, "ExponentPushToken[new]")

        scan_store.forget_push_token(OWNER, "ExponentPushToken[old]")
        assert scan_store.push_token(OWNER) == "ExponentPushToken[new]"

        scan_store.forget_push_token(OWNER, "ExponentPushToken[new]")
        assert scan_store.push_token(OWNER) is None

    def test_forgetting_the_token(self, redis_db):
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        scan_store.forget_push_token(OWNER)

        assert scan_store.push_token(OWNER) is None


@contextmanager
def _out_of_memory(redis_db):
    """The test Redis full: ``noeviction``, and ``maxmemory`` below what it uses.

    It changes the whole test server for the block, and loads every script
    again under it, as a Redis that just restarted would.
    """
    before = redis_db.config_get("maxmemory", "maxmemory-policy")
    # The policy first, so a maxmemory below the usage never evicts anything.
    redis_db.config_set("maxmemory-policy", "noeviction")
    redis_db.config_set("maxmemory", 1)
    redis_db.script_flush()
    try:
        yield
    finally:
        redis_db.config_set("maxmemory", before["maxmemory"])
        redis_db.config_set("maxmemory-policy", before["maxmemory-policy"])


@pytest.mark.redis
class TestOutOfMemoryOnRedis:
    """A full Redis refuses new photos, and nothing else a scan needs to end.

    Ending a scan is what frees memory, so a Redis that refused it would stay
    full until the photos expired, days later.
    """

    def test_only_a_new_photo_is_refused(self, redis_db):
        _accept_real(scan_id="scan-1")
        _confirm_real(scan_id="scan-1")
        _accept_real(scan_id="scan-2")
        _accept_real(scan_id="scan-3")
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")
        assert scan_store.claim(OWNER, "scan-1", task_id="t-1", fence="f-1")

        with _out_of_memory(redis_db):
            with pytest.raises(redis.exceptions.OutOfMemoryError):
                _accept_real(scan_id="scan-4", photo=b"more-bytes")
            # A worker still claims, releases and commits; the phone still
            # checks and deletes its scans.
            assert scan_store.claim(OWNER, "scan-2", task_id="t-2", fence="f-2")
            assert scan_store.release(OWNER, "scan-2", fence="f-2")
            assert _confirm_real(scan_id="scan-2").status == "queued"
            assert _lookup_real(scan_id="scan-2")[0].status == "queued"
            assert scan_store.commit(
                OWNER, "scan-1", fence="f-1", status="ready", receipt_json="{}"
            )
            scan_store.delete(OWNER, "scan-2")
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        # The commit and the delete dropped their photos and pending bytes.
        assert redis_db.exists(f"scan:{OWNER}:scan-1:photo") == 0
        assert redis_db.exists(f"scan:{OWNER}:scan-2:photo") == 0
        assert _pending(redis_db) == (10, {f"{OWNER}:scan-3".encode(): b"10"})
        assert redis_db.exists(f"scan:{OWNER}:scan-4") == 0
        assert scan_store.push_token(OWNER) is None
