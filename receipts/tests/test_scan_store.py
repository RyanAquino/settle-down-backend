"""The scan store: its Python side with Redis mocked, then its scripts on a real Redis.

The mocked tests pin how replies are read and which keys and arguments each
script gets. The tests marked ``redis`` run the Lua scripts themselves:
accepting, replays, conflicts, tombstones, fencing and lazy requeueing (see
``conftest.py`` for the Redis they need).
"""

from unittest.mock import MagicMock, patch

import pytest
import redis
from django.test import override_settings

from receipts import scan_store
from receipts.scan_store import (
    PUSH_TOKEN_TTL_SECONDS,
    Accepted,
    AlreadyFinished,
    Claim,
    Discarded,
    FinishedScan,
    Held,
    PushHeld,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    WritesRefusedError,
)
from receipts.tests.conftest import REFUSALS

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
OTHER_OWNER = "3b4c5d6e-7f80-4912-a3b4-c5d6e7f80912"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"
STATE = f"scan:{OWNER}:{SCAN_ID}"
PHOTO_URL = "https://res.cloudinary.com/demo/image/upload/v1/abc.jpg"
PHOTO_ID = "abc"


class ScriptedRedis:
    """A Redis client whose Lua scripts answer with canned replies, or raise
    the canned error."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def register_script(self, source):
        def run(keys, args):
            self.calls.append((source, keys, args))
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        return run


@pytest.fixture
def scripted():
    """Answers the next scripts in order; ``scripted(*replies)``."""
    with patch("receipts.scan_store.get_redis_connection") as connection:

        def answer(*replies):
            client = ScriptedRedis(*replies)
            connection.return_value = client
            return client

        yield answer


def _accept(digest="digest-1", captured_label=None):
    return scan_store.accept(
        OWNER,
        SCAN_ID,
        digest=digest,
        photo_url=PHOTO_URL,
        photo_id=PHOTO_ID,
        captured_at=CAPTURED_AT,
        captured_label=captured_label,
    )


class TestRecogniseReplies:
    @override_settings(SCAN_REQUEUE_AFTER=600)
    def test_a_new_id(self, scripted):
        """It is reserved for the time its photo takes to be hosted."""
        client = scripted([b"new"])

        assert scan_store.recognise(OWNER, SCAN_ID, digest="digest-1") is None
        ((source, keys, args),) = client.calls
        assert source is scan_store._RECOGNISE
        assert (keys, args) == (
            [STATE],
            ["digest-1", 600_000, scan_store.RESERVATION_SECONDS * 1000],
        )

    @pytest.mark.parametrize(
        ("reply", "accepted"),
        [
            (
                [b"replay", 0, b"ready", CAPTURED_AT.encode(), b"{}"],
                Accepted(ScanRecord("ready", CAPTURED_AT, "{}"), False, False),
            ),
            (
                [b"replay", 1, b"queued", CAPTURED_AT.encode(), None],
                Accepted(ScanRecord("queued", CAPTURED_AT, None), False, True),
            ),
        ],
    )
    def test_a_replay(self, scripted, reply, accepted):
        scripted(reply)

        assert scan_store.recognise(OWNER, SCAN_ID, digest="digest-1") == accepted

    @pytest.mark.parametrize(
        ("reply", "error"),
        [([b"deleted"], ScanDeletedError), ([b"conflict"], ScanConflictError)],
    )
    def test_refusals(self, scripted, reply, error):
        scripted(reply)

        with pytest.raises(error):
            scan_store.recognise(OWNER, SCAN_ID, digest="digest-1")


class TestAcceptReplies:
    @override_settings(SCAN_RESULT_TTL=60, SCAN_REQUEUE_AFTER=600)
    def test_a_new_scan(self, scripted):
        client = scripted([b"accepted", 1, b"queued", CAPTURED_AT.encode(), None])

        accepted = _accept()

        assert accepted == Accepted(
            record=ScanRecord(
                status="queued", captured_at=CAPTURED_AT, receipt_json=None
            ),
            created=True,
            needs_message=True,
        )
        ((source, keys, args),) = client.calls
        assert source is scan_store._ACCEPT
        assert keys == [STATE]
        assert args == [
            "digest-1",
            PHOTO_URL,
            PHOTO_ID,
            CAPTURED_AT,
            "",
            60_000,
            600_000,
        ]

    def test_a_new_scan_keeps_how_the_phone_shows_its_capture_time(self, scripted):
        client = scripted([b"accepted", 1, b"queued", CAPTURED_AT.encode(), None])

        _accept(captured_label="7:05 PM")

        ((_, _, args),) = client.calls
        assert args[4] == "7:05 PM"

    def test_an_id_taken_in_the_meantime_is_a_replay(self, scripted):
        scripted(
            [b"replay", 0, b"ready", CAPTURED_AT.encode(), b'{"en_shop_name": "X"}']
        )

        accepted = _accept()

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
        [([b"deleted"], ScanDeletedError), ([b"conflict"], ScanConflictError)],
    )
    def test_refusals(self, scripted, reply, error):
        scripted(reply)

        with pytest.raises(error):
            _accept()

    def test_an_unknown_status_is_an_error(self, scripted):
        scripted([b"replay", 0, b"archived", CAPTURED_AT.encode(), None])

        with pytest.raises(ValueError, match="archived"):
            _accept()


class TestLookupAndConfirmReplies:
    @override_settings(SCAN_REQUEUE_AFTER=600)
    def test_lookup(self, scripted):
        client = scripted([b"queued", CAPTURED_AT.encode(), None, 1])

        record, stuck = scan_store.lookup(OWNER, SCAN_ID)

        assert record == ScanRecord("queued", CAPTURED_AT, None)
        assert stuck is True
        ((source, keys, args),) = client.calls
        assert source is scan_store._LOOKUP
        assert (keys, args) == ([STATE], [600_000])

    def test_lookup_of_an_unknown_scan(self, scripted):
        scripted([None, None, None, 0])

        with pytest.raises(KeyError):
            scan_store.lookup(OWNER, SCAN_ID)

    def test_lookup_of_a_deleted_scan(self, scripted):
        scripted([b"deleted", None, None, 0])

        with pytest.raises(ScanDeletedError):
            scan_store.lookup(OWNER, SCAN_ID)

    def test_confirm(self, scripted):
        client = scripted([b"processing", CAPTURED_AT.encode(), None])

        record = scan_store.confirm(OWNER, SCAN_ID)

        assert record == ScanRecord("processing", CAPTURED_AT, None)
        ((source, keys, args),) = client.calls
        assert source is scan_store._CONFIRM
        assert (keys, args) == ([STATE], [])

    def test_confirm_of_a_scan_that_expired(self, scripted):
        scripted([None, None, None])

        with pytest.raises(KeyError):
            scan_store.confirm(OWNER, SCAN_ID)

    def test_confirm_of_a_deleted_scan(self, scripted):
        scripted([b"deleted", None, None])

        with pytest.raises(ScanDeletedError):
            scan_store.confirm(OWNER, SCAN_ID)


class TestWorkerReplies:
    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_claim(self, scripted):
        """The scan is held for the hard time limit plus a minute."""
        client = scripted(
            [1, 2, PHOTO_URL.encode(), PHOTO_ID.encode(), CAPTURED_AT.encode()]
        )

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert claim == Claim(
            fence="fence-1",
            attempts=2,
            photo_url=PHOTO_URL,
            photo_id=PHOTO_ID,
            captured_at=CAPTURED_AT,
        )
        ((source, keys, args),) = client.calls
        assert source is scan_store._CLAIM
        assert keys == [STATE]
        assert args == ["task-1", "fence-1", 360_000]

    def test_a_claim_of_a_scan_stored_before_redis_last_started(self, scripted):
        """Its photo may be a filed receipt's image, so the claim gives no
        public ID to destroy."""
        scripted([1, 1, PHOTO_URL.encode(), None, CAPTURED_AT.encode()])

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert claim == Claim(
            fence="fence-1",
            attempts=1,
            photo_url=PHOTO_URL,
            photo_id=None,
            captured_at=CAPTURED_AT,
        )

    @pytest.mark.parametrize(
        "reply", [[0, b"processing", None], [0, b"deleted", None], [0, None, None]]
    )
    def test_a_scan_that_is_not_waiting(self, scripted, reply):
        scripted(reply)

        assert scan_store.claim(OWNER, SCAN_ID, task_id="t", fence="f") is None

    @pytest.mark.parametrize(
        ("reply", "finished"),
        [
            (
                [0, b"unreadable", PHOTO_ID.encode()],
                AlreadyFinished("unreadable", PHOTO_ID),
            ),
            ([0, b"failed", PHOTO_ID.encode()], AlreadyFinished("failed", PHOTO_ID)),
            ([0, b"failed", None], AlreadyFinished("failed", None)),
            ([0, b"ready", None], AlreadyFinished("ready", None)),
            ([0, b"needs_review", None], AlreadyFinished("needs_review", None)),
        ],
    )
    def test_a_scan_an_earlier_run_finished(self, scripted, reply, finished):
        """That run may have ended between its commit and what it queues next."""
        scripted(reply)

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="t", fence="f")

        assert claim == finished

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
        assert keys == [STATE]
        assert args == ["fence-1", "ready", sent, 60_000]

    @override_settings(SCAN_RESULT_TTL=60)
    @pytest.mark.parametrize(
        ("reply", "discarded"),
        [
            ([b"queued", PHOTO_ID.encode()], Discarded("queued", PHOTO_ID)),
            ([b"deleted", None], Discarded("deleted", None)),
            ([None, None], Discarded(None, None)),
        ],
    )
    def test_delete(self, scripted, reply, discarded):
        client = scripted(reply)

        assert scan_store.delete(OWNER, SCAN_ID) == discarded
        ((source, keys, args),) = client.calls
        assert source is scan_store._DELETE
        assert (keys, args) == ([STATE], [60_000])

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    @pytest.mark.parametrize(
        ("reply", "claimed"),
        [
            (
                [1, b"ready", CAPTURED_AT.encode(), b"{}", b"7:05 PM"],
                FinishedScan("ready", CAPTURED_AT, "{}", "7:05 PM"),
            ),
            (
                [1, b"failed", CAPTURED_AT.encode(), None, None],
                FinishedScan("failed", CAPTURED_AT, None),
            ),
            ([0, 359_001], PushHeld(seconds_left=360)),
            ([0, 1], PushHeld(seconds_left=1)),
            (None, None),
        ],
    )
    def test_claim_push(self, scripted, reply, claimed):
        """The push is held as long as a scan: the hard time limit plus a
        minute. A scan with no label was uploaded without the phone's time. No
        reply means there is no push to send: the scan is unknown, deleted or
        still going, or its push was sent."""
        client = scripted(reply)

        assert scan_store.claim_push(OWNER, SCAN_ID, fence="fence-1") == claimed
        ((source, keys, args),) = client.calls
        assert source is scan_store._CLAIM_PUSH
        assert (keys, args) == ([STATE], ["fence-1", 360_000])

    def test_commit_push(self, scripted):
        client = scripted(None)

        scan_store.commit_push(OWNER, SCAN_ID)

        ((source, keys, args),) = client.calls
        assert source is scan_store._COMMIT_PUSH
        assert (keys, args) == ([STATE], [])

    def test_release_push(self, scripted):
        client = scripted(None)

        scan_store.release_push(OWNER, SCAN_ID, fence="fence-1")

        ((source, keys, args),) = client.calls
        assert source is scan_store._RELEASE_PUSH
        assert (keys, args) == ([STATE], ["fence-1"])


MISCONF = (
    "MISCONF Redis is configured to save RDB snapshots, but it's currently "
    "unable to persist to disk. Commands that may modify the data set are "
    "disabled, because this instance is configured to report errors during "
    "writes if RDB snapshotting fails (stop-writes-on-bgsave-error option). "
    "Please check the Redis logs for details about the RDB error."
)
BY_SCRIPT = " script: e4228a82399894809b92e145aa5752a882d80e14, on @user_script:64."
BY_SCRIPT_ON_REDIS_6 = (
    "Error running script (call to f_86604c3fefb328f6174c861884a72d242935746f): "
    "@user_script:1: @user_script: 1: -"
)
REFUSED_WRITES = [
    redis.ResponseError(MISCONF),
    redis.ResponseError(MISCONF + BY_SCRIPT),
    redis.ResponseError("NOREPLICAS Not enough good replicas to write."),
    redis.ResponseError("NOREPLICAS Not enough good replicas to write." + BY_SCRIPT),
    redis.ReadOnlyError("You can't write against a read only replica."),
    redis.ReadOnlyError("You can't write against a read only replica." + BY_SCRIPT),
    redis.ResponseError(
        BY_SCRIPT_ON_REDIS_6 + "READONLY You can't write against a read only replica."
    ),
    redis.ResponseError(
        BY_SCRIPT_ON_REDIS_6 + "NOREPLICAS Not enough good replicas to write."
    ),
    redis.ResponseError(BY_SCRIPT_ON_REDIS_6 + MISCONF),
]
"""What redis-py raised for a refused write on a real Redis 6.2, 7.0, 7.2 and
8, from a plain command and from a script. Redis 7 and later put the script
after the error; Redis 6 wraps the error in the script's, which costs
``READONLY`` its exception type."""
FAULTS = [
    redis.ResponseError(
        "WRONGTYPE Operation against a key holding the wrong kind of value"
    ),
    redis.ResponseError(
        "user_script:3: attempt to compare nil with number" + BY_SCRIPT
    ),
    redis.ResponseError(
        "Error running script (call to f_86604c3fefb328f6174c861884a72d242935746f): "
        "@user_script:3: user_script:3: attempt to compare nil with number"
    ),
    redis.ResponseError("unknown command 'MISCONF', with args beginning with: "),
    redis.ResponseError("value is not an integer or out of range: -READONLY "),
    redis.OutOfMemoryError("command not allowed when used memory > 'maxmemory'."),
]
"""Errors that are the call's own fault, or that no retry of it is known to
get past, with two that only mention a refusal's code."""


class TestRefusedWrites:
    """A write Redis refuses for now is told apart from a call that is at fault."""

    @pytest.mark.parametrize("error", REFUSED_WRITES)
    def test_a_refused_write_is_raised_as_such_by_a_script(self, scripted, error):
        scripted(error)

        with pytest.raises(WritesRefusedError) as raised:
            scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert raised.value.__cause__ is error
        assert str(raised.value) == str(error)

    @pytest.mark.parametrize("error", REFUSED_WRITES)
    def test_a_refused_write_is_raised_as_such_by_a_command(self, error):
        client = MagicMock()
        client.set.side_effect = error
        client.delete.side_effect = error
        with patch("receipts.scan_store.get_redis_connection", return_value=client):
            with pytest.raises(WritesRefusedError):
                scan_store.set_push_token(OWNER, "ExponentPushToken[a]")
            with pytest.raises(WritesRefusedError):
                scan_store.forget_push_token(OWNER)

    @pytest.mark.parametrize("error", FAULTS)
    def test_any_other_answer_is_raised_as_it_is(self, scripted, error):
        scripted(error)

        with pytest.raises(redis.ResponseError) as raised:
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )

        assert raised.value is error
        assert not isinstance(error, WritesRefusedError)

    @pytest.mark.parametrize(
        "error", [redis.ConnectionError("reset"), redis.TimeoutError("slow")]
    )
    def test_a_redis_that_cannot_be_reached_is_raised_as_it_is(self, scripted, error):
        scripted(error)

        with pytest.raises(type(error)) as raised:
            scan_store.claim_push(OWNER, SCAN_ID, fence="fence-1")

        assert raised.value is error

    def test_a_refused_write_is_still_a_redis_error(self):
        """The upload, status and delete routes answer any ``RedisError`` with
        "try again later"."""
        assert issubclass(WritesRefusedError, redis.ResponseError)
        assert issubclass(WritesRefusedError, redis.RedisError)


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


def _accept_real(owner=OWNER, scan_id=SCAN_ID, digest="digest-1", label=None):
    return scan_store.accept(
        owner,
        scan_id,
        digest=digest,
        photo_url=PHOTO_URL,
        photo_id=PHOTO_ID,
        captured_at=CAPTURED_AT,
        captured_label=label,
    )


def _recognise_real(digest="digest-1"):
    return scan_store.recognise(OWNER, SCAN_ID, digest=digest)


def _confirm_real(owner=OWNER, scan_id=SCAN_ID):
    return scan_store.confirm(owner, scan_id)


def _lookup_real(owner=OWNER, scan_id=SCAN_ID):
    return scan_store.lookup(owner, scan_id)


@pytest.mark.redis
class TestAcceptOnRedis:
    @override_settings(SCAN_RESULT_TTL=7 * 24 * 60 * 60)
    def test_a_new_scan_is_queued_with_its_photo_reference(self, redis_db):
        assert _recognise_real() is None

        accepted = _accept_real()

        assert accepted.created is True
        assert accepted.needs_message is True
        assert accepted.record == ScanRecord("queued", CAPTURED_AT, None)
        state = redis_db.hgetall(STATE)
        assert state[b"status"] == b"queued"
        assert state[b"captured_at"] == CAPTURED_AT.encode()
        assert (state[b"photo_url"], state[b"photo_id"]) == (
            PHOTO_URL.encode(),
            PHOTO_ID.encode(),
        )
        assert b"captured_label" not in state, "the phone sent no label"
        assert redis_db.keys("scan:*") == [STATE.encode()], "no photo in Redis"
        assert 0 < redis_db.ttl(STATE) <= 7 * 24 * 60 * 60

    def test_the_same_photo_again_is_a_replay(self, redis_db):
        _accept_real()
        _confirm_real()

        recognised = _recognise_real()
        replay = _accept_real()

        assert recognised == replay
        assert replay.created is False
        assert replay.needs_message is False
        assert replay.record.status == "queued"

    def test_a_replay_of_a_scan_never_queued_asks_for_a_message(self, redis_db):
        """Its publish failed, so it was never confirmed."""
        _accept_real()

        recognised = _recognise_real()

        assert recognised is not None
        assert (recognised.created, recognised.needs_message) == (False, True)

    def test_a_different_photo_under_a_known_id_conflicts(self, redis_db):
        _accept_real()

        with pytest.raises(ScanConflictError):
            _recognise_real(digest="digest-2")
        with pytest.raises(ScanConflictError):
            _accept_real(digest="digest-2")

        assert redis_db.hget(STATE, "digest") == b"digest-1"

    def test_a_deleted_scan_stays_deleted(self, redis_db):
        _accept_real()
        scan_store.delete(OWNER, SCAN_ID)

        with pytest.raises(ScanDeletedError):
            _recognise_real()
        with pytest.raises(ScanDeletedError):
            _accept_real()

    def test_recognising_a_new_id_only_reserves_it_briefly(self, redis_db):
        """A write before the photo is hosted, so a Redis that refuses writes
        fails the upload first. Until the accept the ID is still unknown."""
        assert _recognise_real() is None
        assert _recognise_real() is None

        assert redis_db.keys("scan:*") == [STATE.encode()]
        assert redis_db.hgetall(STATE).keys() == {b"reserved_ms"}
        assert 0 < redis_db.pttl(STATE) <= scan_store.RESERVATION_SECONDS * 1000
        with pytest.raises(KeyError):
            _lookup_real()
        with pytest.raises(KeyError):
            _confirm_real()
        assert _claim() is None
        assert _claim_push() is None

        accepted = _accept_real()

        assert accepted.created is True
        assert b"reserved_ms" not in redis_db.hgetall(STATE)
        assert redis_db.ttl(STATE) > scan_store.RESERVATION_SECONDS

    def test_a_reserved_id_deleted_before_its_accept_stays_deleted(self, redis_db):
        assert _recognise_real() is None

        assert scan_store.delete(OWNER, SCAN_ID) == Discarded(None, None)

        with pytest.raises(ScanDeletedError):
            _accept_real()

    @pytest.mark.parametrize("code", REFUSALS)
    def test_a_redis_that_refuses_writes_fails_the_recognise(
        self, redis_db, refusing_writes, code
    ):
        """One that failed a snapshot, a replica after a failover, or one with
        too few replicas: it still serves reads."""
        with refusing_writes(code), pytest.raises(WritesRefusedError):
            _recognise_real()

        assert redis_db.keys("scan:*") == []

    def test_another_owners_scan_is_not_found(self, redis_db):
        """The same ID is a separate scan for another owner."""
        _accept_real()

        with pytest.raises(KeyError):
            _lookup_real(owner=OTHER_OWNER)
        assert _accept_real(owner=OTHER_OWNER, digest="digest-2").created is True


def _claim(task_id="task-1", fence="fence-1"):
    return scan_store.claim(OWNER, SCAN_ID, task_id=task_id, fence=fence)


def _claim_push(fence="push-1"):
    return scan_store.claim_push(OWNER, SCAN_ID, fence=fence)


@pytest.mark.redis
class TestFencingOnRedis:
    def test_a_claim_takes_the_scan_once(self, redis_db):
        """A duplicate message finds it taken."""
        _accept_real()
        _confirm_real()

        claim = _claim()

        assert claim == Claim(
            fence="fence-1",
            attempts=1,
            photo_url=PHOTO_URL,
            photo_id=PHOTO_ID,
            captured_at=CAPTURED_AT,
        )
        assert _lookup_real()[0].status == "processing"
        assert _claim(task_id="task-2", fence="fence-2") is None

    def test_an_unknown_scan_cannot_be_claimed(self, redis_db):
        assert _claim() is None

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_redelivered_copy_never_takes_a_live_claim(self, redis_db):
        """The same task ID: a copy the visibility timeout put back while the
        first delivery still waited for a child or ran, or one whose worker
        died. It looks again once the claim's deadline passes (the hard time
        limit plus a minute, less the time this test took), and then finds the
        scan finished."""
        _accept_real()
        _claim()

        copy = _claim(fence="fence-2")

        assert isinstance(copy, Held)
        assert 355 <= copy.seconds_left <= 360
        state = redis_db.hgetall(STATE)
        assert (state[b"fence"], state[b"attempts"]) == (b"fence-1", b"1")
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
        )
        assert _claim(fence="fence-3") == AlreadyFinished("ready", None)

    @pytest.mark.parametrize(
        ("status", "photo_id"),
        [
            ("unreadable", PHOTO_ID),
            ("failed", PHOTO_ID),
            ("ready", None),
            ("needs_review", None),
        ],
    )
    def test_a_finished_scan_names_the_photo_it_still_may_destroy(
        self, redis_db, status, photo_id
    ):
        """The run that finished it may have ended right after its commit, so
        a later message queues what that run did not: a receipt's photo is
        never named."""
        _accept_real()
        _claim()
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status=status, receipt_json=None
        )

        again = _claim(fence="fence-2")

        assert again == AlreadyFinished(status, photo_id)
        assert redis_db.hget(STATE, "attempts") == b"1"

    def test_only_the_current_claim_commits(self, redis_db):
        """After the worker died and the claim's deadline passed, the
        redelivered message (the same task ID) took the scan back: the old
        claim can no longer commit."""
        _accept_real()
        _claim()
        redis_db.hset(STATE, "deadline_ms", 1)
        retaken = _claim(fence="fence-2")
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
        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
            )
            is False
        )

    def test_a_commit_tried_again_is_acknowledged_and_changes_nothing(self, redis_db):
        """Its first reply was lost: the worker still queues the push."""
        _accept_real()
        _claim()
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

    def test_a_commit_tried_again_after_the_phone_deleted_the_scan_loses(
        self, redis_db
    ):
        _accept_real()
        _claim()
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

        discarded = scan_store.delete(OWNER, SCAN_ID)

        assert discarded == Discarded("processing", PHOTO_ID)
        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )
            is False
        )
        with pytest.raises(ScanDeletedError):
            _lookup_real()
        assert _claim_push() is None

    def test_a_release_puts_the_scan_back_for_its_retry(self, redis_db):
        """The retry keeps its task ID and claims the scan again."""
        _accept_real()
        _claim()

        assert scan_store.release(OWNER, SCAN_ID, fence="other") is False
        assert scan_store.release(OWNER, SCAN_ID, fence="fence-1") is True

        record, stuck = _lookup_real()
        assert (record.status, stuck) == ("queued", False)
        again = _claim(fence="fence-2")
        assert again is not None
        assert again.attempts == 2

    def test_a_claim_past_its_deadline_can_be_taken_by_another_message(self, redis_db):
        _accept_real()
        _claim()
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
        """The claim it lost can no longer commit."""
        _accept_real()
        _claim()
        assert _lookup_real()[1] is False
        redis_db.hset(STATE, "deadline_ms", 1)
        assert _lookup_real()[1] is True

        record = _confirm_real()

        assert record.status == "queued"
        assert _lookup_real()[1] is False
        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )
            is False
        )

    def test_confirming_a_live_claim_leaves_it_alone(self, redis_db):
        _accept_real()
        _claim()

        record = _confirm_real()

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


FINISHED = FinishedScan("ready", CAPTURED_AT, '{"a": 1}')


@pytest.fixture
def finished_scan(redis_db):
    """A scan that ended ``ready``, whose push nobody has claimed yet."""
    _accept_real()
    _claim()
    assert scan_store.commit(
        OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json='{"a": 1}'
    )
    return redis_db


@pytest.mark.redis
class TestPushClaimOnRedis:
    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_finished_scan_gives_its_push_to_one_run_at_a_time(self, finished_scan):
        """A duplicate notify message (a copy the broker put back while the
        first delivery still sends) is never handed the push while that run
        may send it: it looks again when the claim ends, the hard time limit
        plus a minute after it was taken (less the time this test took)."""
        assert _claim_push() == FINISHED

        copy = _claim_push(fence="push-2")

        assert isinstance(copy, PushHeld)
        assert 355 <= copy.seconds_left <= 360
        assert finished_scan.hget(STATE, "push_fence") == b"push-1"

    def test_a_push_claim_whose_reply_was_lost_is_answered_again(self, finished_scan):
        """The run never learned it holds the push, so it asks again under the
        same fence, and no other fence gets the push meanwhile."""
        assert _claim_push() == FINISHED

        assert _claim_push() == FINISHED
        assert isinstance(_claim_push(fence="push-2"), PushHeld)

    def test_a_push_given_back_can_be_claimed_at_once(self, finished_scan):
        """Expo could not take it yet, and the message's retry sends it. Only
        the fence that holds the push gives it back."""
        _claim_push()

        scan_store.release_push(OWNER, SCAN_ID, fence="push-2")
        assert isinstance(_claim_push(fence="push-2"), PushHeld)

        scan_store.release_push(OWNER, SCAN_ID, fence="push-1")
        assert _claim_push(fence="push-2") == FINISHED

    def test_a_push_claim_nobody_ended_lasts_until_its_deadline(self, finished_scan):
        """Its run died while sending, never learned it held the push, or could
        not reach Redis to give it back: the next message to look after the
        deadline sends the push. The run that lost the claim cannot give the
        new one back."""
        _claim_push()
        finished_scan.hset(STATE, "push_deadline_ms", 1)

        assert _claim_push(fence="push-2") == FINISHED

        scan_store.release_push(OWNER, SCAN_ID, fence="push-1")
        assert isinstance(_claim_push(fence="push-3"), PushHeld)

    def test_a_push_that_was_sent_is_never_handed_out_again(self, finished_scan):
        """Not to the run that sent it, not to a later message, and not once
        the claim's deadline has passed."""
        _claim_push()

        scan_store.commit_push(OWNER, SCAN_ID)

        assert _claim_push() is None
        assert _claim_push(fence="push-2") is None
        state = finished_scan.hgetall(STATE)
        assert b"pushed_ms" in state
        assert state.keys().isdisjoint({b"push_fence", b"push_deadline_ms"})

    def test_a_push_sent_after_its_claim_was_lost_still_counts(self, finished_scan):
        """The run outlived its claim and another took the push: once either
        has sent it, neither message sends it again."""
        _claim_push()
        finished_scan.hset(STATE, "push_deadline_ms", 1)
        assert _claim_push(fence="push-2") == FINISHED

        scan_store.commit_push(OWNER, SCAN_ID)

        assert _claim_push(fence="push-2") is None

    def test_the_push_claim_carries_how_the_phone_shows_the_time(self, redis_db):
        """A replay keeps the label the scan was first stored with."""
        _accept_real(label="7:05 PM")
        _accept_real(label="19:05")
        _claim()
        scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
        )

        assert _claim_push() == FinishedScan("failed", CAPTURED_AT, None, "7:05 PM")

    def test_a_scan_still_going_unknown_or_deleted_gives_no_push(self, redis_db):
        """Nor does recording or giving back a push bring such a scan back: an
        unknown one stays unknown, and a tombstone stays as it is."""
        assert _claim_push() is None
        scan_store.commit_push(OWNER, SCAN_ID)
        scan_store.release_push(OWNER, SCAN_ID, fence="push-1")
        assert redis_db.keys("scan:*") == []

        _accept_real()
        assert _claim_push() is None
        _claim()
        assert _claim_push() is None
        scan_store.commit_push(OWNER, SCAN_ID)
        assert not redis_db.hexists(STATE, "pushed_ms")

        scan_store.delete(OWNER, SCAN_ID)
        assert _claim_push() is None
        scan_store.commit_push(OWNER, SCAN_ID)
        scan_store.release_push(OWNER, SCAN_ID, fence="push-1")
        assert redis_db.hgetall(STATE).keys() == {b"status", b"deleted_ms"}

    def test_a_scan_deleted_while_its_push_is_sent_keeps_only_its_tombstone(
        self, finished_scan
    ):
        """The phone picked the result up before the push went out."""
        _claim_push()
        scan_store.delete(OWNER, SCAN_ID)

        scan_store.commit_push(OWNER, SCAN_ID)

        assert finished_scan.hgetall(STATE).keys() == {b"status", b"deleted_ms"}


@pytest.mark.redis
@pytest.mark.parametrize("code", REFUSALS)
class TestRefusedWritesOnRedis:
    """A real Redis that serves reads and refuses writes, each way a default
    Redis can be brought to it (see ``conftest.REFUSALS``)."""

    def test_every_write_is_refused_as_such_and_changes_nothing(
        self, redis_db, refusing_writes, code
    ):
        """A script meets the refusal at its first write, after its reads, so
        it has changed nothing by then. A call with nothing to write is
        answered as ever."""
        _accept_real()
        _claim()
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")
        before = redis_db.hgetall(STATE)
        other_id = "1f8fad5b-d9cb-469f-a165-70867728950e"
        writes = [
            lambda: scan_store.release(OWNER, SCAN_ID, fence="fence-1"),
            lambda: scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            ),
            lambda: scan_store.delete(OWNER, SCAN_ID),
            lambda: scan_store.recognise(OWNER, other_id, digest="digest-2"),
            lambda: _accept_real(scan_id=other_id),
            lambda: scan_store.set_push_token(OWNER, "ExponentPushToken[b]"),
            lambda: scan_store.forget_push_token(OWNER),
            lambda: scan_store.forget_push_token(OWNER, "ExponentPushToken[a]"),
        ]

        with refusing_writes(code):
            for write in writes:
                with pytest.raises(WritesRefusedError) as raised:
                    write()
                assert isinstance(raised.value.__cause__, redis.ResponseError)
            assert _lookup_real() == (
                ScanRecord("processing", CAPTURED_AT, None),
                False,
            )
            assert scan_store.push_token(OWNER) == "ExponentPushToken[a]"
            assert _claim(task_id="task-2", fence="fence-2") is None
            assert _claim_push() is None

        assert redis_db.hgetall(STATE) == before
        assert redis_db.keys("scan:*") == [STATE.encode()]
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
        )

    def test_a_push_cannot_be_claimed_or_recorded_meanwhile(
        self, finished_scan, refusing_writes, code
    ):
        before = finished_scan.hgetall(STATE)

        with refusing_writes(code):
            with pytest.raises(WritesRefusedError):
                _claim_push()
            with pytest.raises(WritesRefusedError):
                scan_store.commit_push(OWNER, SCAN_ID)
            scan_store.release_push(OWNER, SCAN_ID, fence="push-1")

        assert finished_scan.hgetall(STATE) == before
        assert _claim_push() == FINISHED


@pytest.mark.redis
class TestDeleteAndTokensOnRedis:
    @override_settings(SCAN_RESULT_TTL=60)
    def test_deleting_an_unknown_scan_leaves_a_tombstone(self, redis_db):
        """Deleted again, it finds the tombstone, which has no photo."""
        assert scan_store.delete(OWNER, SCAN_ID) == Discarded(None, None)

        assert redis_db.hget(STATE, "status") == b"deleted"
        assert 55 < redis_db.ttl(STATE) <= 60
        with pytest.raises(ScanDeletedError):
            _accept_real()
        assert scan_store.delete(OWNER, SCAN_ID) == Discarded("deleted", None)

    @pytest.mark.parametrize("status", ["queued", "processing", "ready", "failed"])
    def test_a_delete_says_what_the_scan_was_and_its_photo(self, redis_db, status):
        """The caller destroys the photo of a scan that had not finished."""
        _accept_real()
        if status != "queued":
            _claim()
        if status in {"ready", "failed"}:
            assert scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status=status, receipt_json=None
            )

        assert scan_store.delete(OWNER, SCAN_ID) == Discarded(status, PHOTO_ID)
        assert redis_db.hgetall(STATE).keys() == {b"status", b"deleted_ms"}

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


@pytest.mark.redis
class TestRestartOnRedis:
    """A scan stored by an earlier Redis process never gives its photo away.

    Redis restarts from its last snapshot, which can hold a scan that finished
    since as still unfinished: its photo may already be the image of a receipt
    the phone filed to Settle Up, so neither the claim nor the delete names it
    for destruction. The scan keeps the run ID of the Redis that stored it.
    """

    def test_a_scan_remembers_the_redis_that_stored_it(self, redis_db):
        _accept_real()

        stored = redis_db.hget(STATE, "redis_run_id")

        assert stored == redis_db.info("server")["run_id"].encode()
        assert _claim().photo_id == PHOTO_ID

    def test_a_scan_stored_before_redis_last_started_gives_no_photo(self, redis_db):
        _accept_real()
        redis_db.hset(STATE, "redis_run_id", "0" * 40)

        claim = _claim()

        assert isinstance(claim, Claim)
        assert (claim.photo_url, claim.photo_id) == (PHOTO_URL, None)
        assert scan_store.commit(
            OWNER, SCAN_ID, fence="fence-1", status="failed", receipt_json=None
        )
        assert _claim(task_id="task-2") == AlreadyFinished("failed", None)
        assert scan_store.delete(OWNER, SCAN_ID) == Discarded("failed", None)
