"""The scan store: its Python side with Redis mocked, then its calls on a real Redis.

The mocked tests pin what each call reads, writes and answers, on a scripted
Redis that records what its transactions send (``transacted``) and what
``lookup`` reads (``read_at_once``). What each call decides, state by state,
is in ``test_scan_decisions.py``. The tests marked ``redis`` run the
transactions themselves: accepting, replays, conflicts, tombstones, fencing,
lazy requeueing, and what another client, a dropped connection, a lost reply
or a stalled Redis does to a transaction (see ``conftest.py`` for the Redis
they need).
"""

import time
from contextlib import contextmanager
from unittest.mock import MagicMock, call, patch
from urllib.parse import urlencode, urlsplit

import pytest
import redis
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings
from django_redis import get_redis_connection
from redis.backoff import NoBackoff
from redis.commands.core import BasicKeyCommands, HashCommands, ManagementCommands
from redis.connection import Connection
from redis.exceptions import ExecAbortError
from redis.retry import Retry

from receipts import scan_store
from receipts.scan_decisions import Decided, Writes
from receipts.scan_store import (
    PUSH_TOKEN_TTL_SECONDS,
    TRANSACTION_TRIES,
    Accepted,
    AlreadyFinished,
    Claim,
    ContendedError,
    Discarded,
    FinishedScan,
    Held,
    PushHeld,
    ScanConflictError,
    ScanDeletedError,
    ScanRecord,
    WritesRefusedError,
)
from receipts.tests.conftest import REDIS_TEST_URL, REFUSALS

OWNER = "8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11"
OTHER_OWNER = "3b4c5d6e-7f80-4912-a3b4-c5d6e7f80912"
SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"
STATE = f"scan:{OWNER}:{SCAN_ID}"
PHOTO_URL = "https://res.cloudinary.com/demo/image/upload/v1/abc.jpg"
PHOTO_ID = "abc"
TOKEN = f"push-token:{OWNER}"


class Dropped:
    """A connection that fails with ``error`` while it watches the key.

    redis-py raises a ``WatchError`` from the callback its retry calls while
    it handles the failure, so Python gives the ``WatchError`` the failure as
    its context, whatever the caller is handling. ``lose_the_watch`` raises it
    the same way.
    """

    def __init__(self, error):
        self.error = error

    def lose_the_watch(self):
        try:
            raise self.error
        except type(self.error):
            self._watch_error()

    def _watch_error(self):
        raise redis.WatchError(
            f"A {type(self.error).__name__} occurred while watching one or more keys"
        )


class ScriptedTransaction(HashCommands, BasicKeyCommands, ManagementCommands):
    """The scan store's transaction on a scripted Redis, which records it.

    Its data commands are redis-py's own, which build each command and hand
    it to ``execute_command``, so a call redis-py would read otherwise than
    the scan store means is recorded as redis-py would send it, or fails as
    redis-py would. ``HSET``'s fields and values are recorded as one mapping.
    The protocol those commands share declares an event dispatcher, which
    none of them uses, so mypy takes the fake for abstract where it is made.

    ``GET`` and ``HGETALL`` answer ``values`` in turn, one per read, and the
    last one again for every later read. ``TIME`` answers ``clock``, and
    ``INFO`` a server whose run ID is ``run_id``. ``faults`` maps a command to
    what it meets on each of its turns: an error to raise, None to go
    through, or ``Dropped(error)``, which is raised as redis-py raises it, a
    ``WatchError`` with the failure as its context. An error raised as it is
    gets the exception the caller is handling, if any, as its context, as
    redis-py's ``WatchError`` for a changed key does. ``sent`` lists every
    command, with its arguments, in the order the scan store gave them; the
    ones between ``MULTI`` and ``EXEC`` are queued, and redis-py sends them
    with the ``EXEC``.
    """

    def __init__(self, values, faults, connection, clock, run_id):
        self.values = list(values)
        self.faults = {command: list(turns) for command, turns in faults.items()}
        self.connection = connection
        self.clock = clock
        self.run_id = run_id
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def _send(self, *command):
        self.sent.append(command)
        turns = self.faults.get(command[0])
        fault = turns.pop(0) if turns else None
        if isinstance(fault, Dropped):
            fault.lose_the_watch()
        if fault is not None:
            raise fault

    def _read(self):
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]

    def execute_command(self, *command, **options):
        """Record a data command as redis-py built it, and answer it."""
        name = command[0]
        if name == "HSET":
            pairs = command[2:]
            command = (
                name,
                command[1],
                dict(zip(pairs[::2], pairs[1::2], strict=True)),
            )
        self._send(*command)
        if name in {"GET", "HGETALL"}:
            return self._read()
        if name == "TIME":
            return self.clock
        if name == "INFO":
            return {"run_id": self.run_id, "redis_version": "8.10.3"}
        return None

    def watch(self, *names):
        self._send("WATCH", *names)

    def unwatch(self):
        self._send("UNWATCH")

    def multi(self):
        self._send("MULTI")

    def execute(self):
        self._send("EXEC")


def _reads(transaction):
    return sum(command[0] in {"GET", "HGETALL"} for command in transaction.sent)


CLOCK = (1_780_000_000, 123_999)
"""What the scripted Redis answers ``TIME`` with: seconds and microseconds,
which round up to the next millisecond."""
NOW_MS = 1_780_000_000_123
"""``CLOCK`` in whole milliseconds, as the scan store reads it and the scripts
it replaced did (``math.floor``), never rounded up."""
RUN_ID = "4c3f0d0f0b6e4b3a9e5f3b2d1c0a99887766aabb"
"""The run ID of the Redis process the scripted Redis is."""


@pytest.fixture
def transacted():
    """Runs the next transaction on a scripted Redis:
    ``transacted(*values, faults=..., connection=...)``.

    ``connection`` is the one that watches, by default as the project's cache
    builds it: no health check, no retries. The scripted Redis's clock reads
    ``CLOCK``, and its run ID is ``RUN_ID``.
    """
    with (
        patch("receipts.scan_store.get_redis_connection"),
        patch("receipts.scan_store._Transaction") as opened,
    ):

        def script(*values, faults=None, connection=None):
            transaction = ScriptedTransaction(  # type: ignore[abstract]
                values, faults or {}, connection or Connection(), CLOCK, RUN_ID
            )
            opened.return_value = transaction
            return transaction

        yield script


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


def _hash(**fields):
    """A scan's hash as redis-py reads it, every name and value in bytes."""
    return {name.encode(): str(value).encode() for name, value in fields.items()}


FINISHED_HASH = _hash(
    status="ready",
    captured_at=CAPTURED_AT,
    result="{}",
    captured_label="7:05 PM",
    photo_url=PHOTO_URL,
    photo_id=PHOTO_ID,
)
"""A scan that ended ``ready``, whose push nobody has claimed."""
READ_SCAN = [("WATCH", STATE), ("HGETALL", STATE), ("TIME",)]
"""What a transaction on a scan sends before it decides."""


QUEUED_HASH = _hash(
    status="queued",
    digest="digest-1",
    photo_url=PHOTO_URL,
    photo_id=PHOTO_ID,
    captured_at=CAPTURED_AT,
    attempts=1,
    redis_run_id=RUN_ID,
)
"""A scan waiting to be read, claimed once before, which the Redis process
serving it stored."""
CLAIMED_HASH = {
    **QUEUED_HASH,
    **_hash(
        status="processing",
        fence="fence-1",
        task_id="task-1",
        deadline_ms=1_780_000_359_124,
    ),
}
"""``QUEUED_HASH`` claimed by ``task-1`` under ``fence-1``, with 359 001 ms of
its claim left."""
TOMBSTONE_HASH = _hash(status="deleted", deleted_ms=1)
RESERVED_HASH = _hash(reserved_ms=1_779_999_990_123)
"""An ID ``recognise`` reserved 10 s before ``NOW_MS``."""
NEW_SCAN = {
    "status": "queued",
    "digest": "digest-1",
    "photo_url": PHOTO_URL,
    "photo_id": PHOTO_ID,
    "captured_at": CAPTURED_AT,
    "attempts": 0,
    "created_ms": NOW_MS,
    "redis_run_id": RUN_ID,
}
"""What ``_accept`` stores at ``NOW_MS``, on the Redis process ``RUN_ID``."""


class TestUploadCalls:
    """Recognising and accepting an upload, as transactions on a scripted
    Redis: what each reads, writes and answers. What each decides, state by
    state, is in ``test_scan_decisions.py``."""

    def test_a_new_id_is_reserved_while_its_photo_is_hosted(self, transacted):
        """For a minute, which bounds what a failed upload leaves."""
        transaction = transacted({})

        assert scan_store.recognise(OWNER, SCAN_ID, digest="digest-1") is None
        assert transaction.sent == [
            *READ_SCAN,
            ("MULTI",),
            ("HSET", STATE, {"reserved_ms": NOW_MS}),
            ("PEXPIRE", STATE, 60_000),
            ("EXEC",),
        ]

    @override_settings(SCAN_REQUEUE_AFTER=600)
    @pytest.mark.parametrize(
        ("enqueued_ms", "needs_message"),
        [(1_779_999_400_123, True), (1_779_999_400_124, False)],
    )
    def test_a_known_id_is_a_replay_that_writes_nothing(
        self, transacted, enqueued_ms, needs_message
    ):
        """It asks for a message once none was recorded for 600 s: 600 000 ms
        before ``NOW_MS``, and not 599 999."""
        transaction = transacted({**QUEUED_HASH, **_hash(enqueued_ms=enqueued_ms)})

        replay = scan_store.recognise(OWNER, SCAN_ID, digest="digest-1")

        assert replay == Accepted(
            ScanRecord("queued", CAPTURED_AT, None),
            created=False,
            needs_message=needs_message,
        )
        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]

    @pytest.mark.parametrize(
        ("stored", "error"),
        [
            (TOMBSTONE_HASH, ScanDeletedError),
            ({**QUEUED_HASH, **_hash(digest="digest-2")}, ScanConflictError),
        ],
    )
    def test_a_deleted_id_or_another_photo_is_refused(self, transacted, stored, error):
        """By either call, with nothing written."""
        recognising = transacted(stored)
        with pytest.raises(error):
            scan_store.recognise(OWNER, SCAN_ID, digest="digest-1")

        accepting = transacted(stored)
        with pytest.raises(error):
            _accept()

        assert recognising.sent == READ_SCAN
        assert accepting.sent == [*READ_SCAN, ("INFO", "server")]

    @override_settings(SCAN_RESULT_TTL=60)
    @pytest.mark.parametrize(
        ("captured_label", "stored"),
        [(None, {}), ("7:05 PM", {"captured_label": "7:05 PM"})],
    )
    def test_a_new_scan_takes_the_place_of_its_reservation(
        self, transacted, captured_label, stored
    ):
        """It reads which Redis process serves it, and keeps that run ID, and
        how the phone shows the capture time when it sent that. It is kept
        for the result TTL and asks for its first message."""
        transaction = transacted(RESERVED_HASH)

        accepted = _accept(captured_label=captured_label)

        assert accepted == Accepted(
            ScanRecord("queued", CAPTURED_AT, None), created=True, needs_message=True
        )
        assert transaction.sent == [
            *READ_SCAN,
            ("INFO", "server"),
            ("MULTI",),
            ("DEL", STATE),
            ("HSET", STATE, {**NEW_SCAN, **stored}),
            ("PEXPIRE", STATE, 60_000),
            ("EXEC",),
        ]

    @override_settings(SCAN_REQUEUE_AFTER=600)
    @pytest.mark.parametrize(
        ("enqueued_ms", "needs_message"),
        [(1_779_999_400_123, True), (1_779_999_400_124, False)],
    )
    def test_an_id_taken_meanwhile_is_a_replay(
        self, transacted, enqueued_ms, needs_message
    ):
        """Another upload of the photo stored the scan between this one's read
        and its write, so Redis applied nothing, and the second read finds
        that scan: nothing is written, and the caller destroys its photo. It
        asks for a message as ``recognise`` does, once none was recorded for
        600 s: 600 000 ms before ``NOW_MS``, and not 599 999."""
        transaction = transacted(
            RESERVED_HASH,
            {**QUEUED_HASH, **_hash(enqueued_ms=enqueued_ms)},
            faults={"EXEC": [_changed()]},
        )

        replay = _accept()

        assert replay == Accepted(
            ScanRecord("queued", CAPTURED_AT, None),
            created=False,
            needs_message=needs_message,
        )
        assert transaction.sent[9:] == [*READ_SCAN, ("INFO", "server"), ("UNWATCH",)]

    def test_an_accept_whose_reply_was_lost_is_not_decided_again(self, transacted):
        """Redis may have stored the scan, and a second decision would read it
        as another upload's and answer a replay: the caller would destroy the
        photo of the scan it had just stored."""
        error = redis.ConnectionError("Connection closed by server.")
        transaction = transacted(RESERVED_HASH, faults={"EXEC": [Dropped(error)]})

        with pytest.raises(redis.ConnectionError) as raised:
            _accept()

        assert raised.value is error
        assert _reads(transaction) == 1

    def test_an_unknown_status_is_an_error(self, transacted):
        transacted({**QUEUED_HASH, **_hash(status="archived")})

        with pytest.raises(ValueError, match="archived"):
            _accept()


@pytest.fixture
def read_at_once():
    """Answers ``lookup``'s reading on a scripted Redis: ``read_at_once(stored)``.

    It gives the client, whose pipeline answers its ``EXEC`` with ``stored``
    and ``CLOCK``, and records what it is given.
    """
    with patch("receipts.scan_store.get_redis_connection") as connection:

        def script(stored):
            client = connection.return_value
            reading = client.pipeline.return_value.__enter__.return_value
            reading.execute.return_value = [stored, CLOCK]
            return client

        yield script


class TestLookupAndConfirmCalls:
    """Looking a scan up, which only reads, and recording a message, as a
    transaction, on a scripted Redis."""

    @override_settings(SCAN_REQUEUE_AFTER=600)
    @pytest.mark.parametrize(
        ("enqueued_ms", "stuck"),
        [(1_779_999_400_123, True), (1_779_999_400_124, False)],
    )
    def test_a_lookup_reads_the_scan_and_the_clock_in_one_round_trip(
        self, read_at_once, enqueued_ms, stuck
    ):
        """One ``MULTI``/``EXEC``, which a pipeline made with no arguments
        sends, and no ``WATCH``: it writes nothing."""
        client = read_at_once({**QUEUED_HASH, **_hash(enqueued_ms=enqueued_ms)})

        assert scan_store.lookup(OWNER, SCAN_ID) == (
            ScanRecord("queued", CAPTURED_AT, None),
            stuck,
        )
        client.pipeline.assert_called_once_with()
        reading = client.pipeline.return_value.__enter__.return_value
        assert reading.mock_calls == [call.hgetall(STATE), call.time(), call.execute()]

    @pytest.mark.parametrize("stored", [{}, RESERVED_HASH])
    def test_a_lookup_of_an_unknown_or_reserved_scan(self, read_at_once, stored):
        read_at_once(stored)

        with pytest.raises(KeyError):
            scan_store.lookup(OWNER, SCAN_ID)

    def test_a_lookup_of_a_deleted_scan(self, read_at_once):
        read_at_once(TOMBSTONE_HASH)

        with pytest.raises(ScanDeletedError):
            scan_store.lookup(OWNER, SCAN_ID)

    @pytest.mark.parametrize(
        ("stored", "record", "written"),
        [
            (
                QUEUED_HASH,
                ScanRecord("queued", CAPTURED_AT, None),
                [
                    ("MULTI",),
                    ("HSET", STATE, {"enqueued_ms": NOW_MS}),
                    ("EXEC",),
                ],
            ),
            (
                {**CLAIMED_HASH, **_hash(deadline_ms=NOW_MS)},
                ScanRecord("queued", CAPTURED_AT, None),
                [
                    ("MULTI",),
                    ("HSET", STATE, {"status": "queued", "enqueued_ms": NOW_MS}),
                    ("HDEL", STATE, "fence", "deadline_ms", "task_id"),
                    ("EXEC",),
                ],
            ),
            (
                CLAIMED_HASH,
                ScanRecord("processing", CAPTURED_AT, None),
                [("UNWATCH",)],
            ),
        ],
    )
    def test_a_confirm_records_the_message_on_a_scan_waiting_for_one(
        self, transacted, stored, record, written
    ):
        """A queued scan, and a processing one whose claim ended, which goes
        back to the queue; a live claim is left alone."""
        transaction = transacted(stored)

        assert scan_store.confirm(OWNER, SCAN_ID) == record
        assert transaction.sent == [*READ_SCAN, *written]

    @pytest.mark.parametrize("stored", [{}, RESERVED_HASH])
    def test_a_confirm_of_an_unknown_or_reserved_scan(self, transacted, stored):
        """It expired before its message was recorded: nothing is written."""
        transaction = transacted(stored)

        with pytest.raises(KeyError):
            scan_store.confirm(OWNER, SCAN_ID)

        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]

    def test_a_confirm_of_a_deleted_scan(self, transacted):
        transaction = transacted(TOMBSTONE_HASH)

        with pytest.raises(ScanDeletedError):
            scan_store.confirm(OWNER, SCAN_ID)

        assert transaction.sent == READ_SCAN


class TestDeleteCalls:
    """Deleting a scan, as a transaction on a scripted Redis."""

    @override_settings(SCAN_RESULT_TTL=60)
    @pytest.mark.parametrize(
        ("stored", "discarded"),
        [
            (QUEUED_HASH, Discarded("queued", PHOTO_ID)),
            (
                {**QUEUED_HASH, **_hash(redis_run_id="0" * 40)},
                Discarded("queued", None),
            ),
            (TOMBSTONE_HASH, Discarded("deleted", None)),
            ({}, Discarded(None, None)),
        ],
    )
    def test_a_delete_leaves_a_tombstone_for_the_result_ttl(
        self, transacted, stored, discarded
    ):
        """It reads which Redis process serves it, so it names the photo only
        of a scan that process stored."""
        transaction = transacted(stored)

        assert scan_store.delete(OWNER, SCAN_ID) == discarded
        assert transaction.sent == [
            *READ_SCAN,
            ("INFO", "server"),
            ("MULTI",),
            ("DEL", STATE),
            ("HSET", STATE, {"status": "deleted", "deleted_ms": NOW_MS}),
            ("PEXPIRE", STATE, 60_000),
            ("EXEC",),
        ]


class TestWorkerCalls:
    """Claiming, giving back and committing a scan, as transactions on a
    scripted Redis: what each reads, writes and answers. What each decides,
    state by state, is in ``test_scan_decisions.py``."""

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_claim_holds_the_scan_for_the_hard_time_limit_plus_a_minute(
        self, transacted
    ):
        """It reads which Redis process serves it, which stored this scan,
        so the claim names its photo."""
        transaction = transacted(QUEUED_HASH)

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert claim == Claim(
            fence="fence-1",
            attempts=2,
            photo_url=PHOTO_URL,
            photo_id=PHOTO_ID,
            captured_at=CAPTURED_AT,
        )
        assert transaction.sent == [
            *READ_SCAN,
            ("INFO", "server"),
            ("MULTI",),
            (
                "HSET",
                STATE,
                {
                    "attempts": 2,
                    "status": "processing",
                    "fence": "fence-1",
                    "task_id": "task-1",
                    "deadline_ms": 1_780_000_360_123,
                    "started_ms": NOW_MS,
                },
            ),
            ("EXEC",),
        ]

    def test_a_claim_of_a_scan_stored_before_redis_last_started(self, transacted):
        """Its photo may be a filed receipt's image, so the claim gives no
        public ID to destroy."""
        transacted({**QUEUED_HASH, **_hash(redis_run_id="0" * 40)})

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-1", fence="fence-1")

        assert isinstance(claim, Claim)
        assert (claim.photo_url, claim.photo_id) == (PHOTO_URL, None)

    @pytest.mark.parametrize(
        ("task_id", "claimed"),
        [("task-1", Held(seconds_left=360)), ("task-2", None)],
    )
    def test_a_live_claim_is_left_alone(self, transacted, task_id, claimed):
        """Held for its own task, and None for any other."""
        transaction = transacted(CLAIMED_HASH)

        assert scan_store.claim(OWNER, SCAN_ID, task_id=task_id, fence="f") == claimed
        assert transaction.sent == [*READ_SCAN, ("INFO", "server"), ("UNWATCH",)]

    def test_a_finished_scan_is_left_alone_and_names_its_photo(self, transacted):
        transaction = transacted(
            {**QUEUED_HASH, **_hash(status="failed", committed_fence="fence-1")}
        )

        finished = scan_store.claim(OWNER, SCAN_ID, task_id="task-2", fence="f")

        assert finished == AlreadyFinished("failed", PHOTO_ID)
        assert transaction.sent == [*READ_SCAN, ("INFO", "server"), ("UNWATCH",)]

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_scan_claimed_meanwhile_is_decided_again(self, transacted):
        """Another message claimed it between the read and the write, so
        Redis applied nothing, and the second read finds that live claim."""
        transaction = transacted(
            QUEUED_HASH, CLAIMED_HASH, faults={"EXEC": [_changed()]}
        )

        claim = scan_store.claim(OWNER, SCAN_ID, task_id="task-2", fence="fence-2")

        assert claim is None
        assert transaction.sent[7:] == [
            *READ_SCAN,
            ("INFO", "server"),
            ("UNWATCH",),
        ]

    @pytest.mark.parametrize(
        ("fence", "released", "written"),
        [
            (
                "fence-1",
                True,
                [
                    ("MULTI",),
                    ("HSET", STATE, {"status": "queued", "enqueued_ms": NOW_MS}),
                    ("HDEL", STATE, "fence", "deadline_ms", "task_id"),
                    ("EXEC",),
                ],
            ),
            ("fence-2", False, [("UNWATCH",)]),
        ],
    )
    def test_only_the_fence_that_holds_a_scan_releases_it(
        self, transacted, fence, released, written
    ):
        transaction = transacted(CLAIMED_HASH)

        assert scan_store.release(OWNER, SCAN_ID, fence=fence) is released
        assert transaction.sent == [*READ_SCAN, *written]

    def test_a_release_whose_reply_was_lost_is_not_decided_again(self, transacted):
        """Redis may have applied it, and a second decision would read the
        scan queued and answer False: the task would then drop its retry."""
        error = redis.TimeoutError("Timeout reading from socket")
        transaction = transacted(CLAIMED_HASH, faults={"EXEC": [Dropped(error)]})

        with pytest.raises(redis.TimeoutError) as raised:
            scan_store.release(OWNER, SCAN_ID, fence="fence-1")

        assert raised.value is error
        assert _reads(transaction) == 1

    @override_settings(SCAN_RESULT_TTL=60)
    @pytest.mark.parametrize(
        ("receipt_json", "stored"),
        [('{"a": 1}', {"result": '{"a": 1}'}), (None, {})],
    )
    def test_a_commit_keeps_the_outcome_for_the_result_ttl(
        self, transacted, receipt_json, stored
    ):
        transaction = transacted(CLAIMED_HASH)

        assert scan_store.commit(
            OWNER,
            SCAN_ID,
            fence="fence-1",
            status="ready",
            receipt_json=receipt_json,
        )
        assert transaction.sent == [
            *READ_SCAN,
            ("MULTI",),
            (
                "HSET",
                STATE,
                {
                    "status": "ready",
                    "finished_ms": NOW_MS,
                    "committed_fence": "fence-1",
                    **stored,
                },
            ),
            ("HDEL", STATE, "fence", "deadline_ms", "task_id"),
            ("PEXPIRE", STATE, 60_000),
            ("EXEC",),
        ]

    @pytest.mark.parametrize(
        ("fence", "committed"),
        [("fence-1", True), ("fence-2", False)],
    )
    def test_a_finished_scan_acknowledges_only_its_own_commit_again(
        self, transacted, fence, committed
    ):
        """And writes nothing either way."""
        transaction = transacted(
            {**QUEUED_HASH, **_hash(status="ready", committed_fence="fence-1")}
        )

        assert (
            scan_store.commit(
                OWNER, SCAN_ID, fence=fence, status="ready", receipt_json="{}"
            )
            is committed
        )
        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]


class TestPushCalls:
    """Claiming, recording and giving back a push, as transactions on a
    scripted Redis: what each reads, writes and answers. What each decides,
    state by state, is in ``test_scan_decisions.py``."""

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_push_is_claimed_for_the_hard_time_limit_plus_a_minute(self, transacted):
        transaction = transacted(FINISHED_HASH)

        claimed = scan_store.claim_push(OWNER, SCAN_ID, fence="push-1")

        assert claimed == FinishedScan("ready", CAPTURED_AT, "{}", "7:05 PM")
        assert transaction.sent == [
            *READ_SCAN,
            ("MULTI",),
            (
                "HSET",
                STATE,
                {"push_fence": "push-1", "push_deadline_ms": 1_780_000_360_123},
            ),
            ("EXEC",),
        ]

    def test_a_push_another_run_holds_is_left_alone(self, transacted):
        """359 001 ms are left of its claim: 360 whole seconds."""
        transaction = transacted(
            {
                **FINISHED_HASH,
                **_hash(push_fence="push-2", push_deadline_ms=1_780_000_359_124),
            }
        )

        held = scan_store.claim_push(OWNER, SCAN_ID, fence="push-1")

        assert held == PushHeld(seconds_left=360)
        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]

    def test_a_scan_with_no_push_to_send_is_left_alone(self, transacted):
        transaction = transacted({})

        assert scan_store.claim_push(OWNER, SCAN_ID, fence="push-1") is None
        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]

    @override_settings(CELERY_TASK_TIME_LIMIT=300)
    def test_a_push_claimed_meanwhile_is_decided_again(self, transacted):
        """Another run claimed it between the read and the write, so Redis
        applied nothing, and the second read finds that run's claim."""
        transaction = transacted(
            FINISHED_HASH,
            {
                **FINISHED_HASH,
                **_hash(push_fence="push-2", push_deadline_ms=1_780_000_360_000),
            },
            faults={"EXEC": [_changed()]},
        )

        held = scan_store.claim_push(OWNER, SCAN_ID, fence="push-1")

        assert held == PushHeld(seconds_left=360)
        assert transaction.sent[6:] == [*READ_SCAN, ("UNWATCH",)]

    def test_a_push_that_was_sent_is_recorded_and_its_claim_ended(self, transacted):
        transaction = transacted(
            {**FINISHED_HASH, **_hash(push_fence="push-1", push_deadline_ms=1)}
        )

        scan_store.commit_push(OWNER, SCAN_ID)

        assert transaction.sent == [
            *READ_SCAN,
            ("MULTI",),
            ("HSET", STATE, {"pushed_ms": NOW_MS}),
            ("HDEL", STATE, "push_fence", "push_deadline_ms"),
            ("EXEC",),
        ]

    def test_a_tombstone_records_no_push(self, transacted):
        transaction = transacted(_hash(status="deleted", deleted_ms=1))

        scan_store.commit_push(OWNER, SCAN_ID)

        assert transaction.sent == [*READ_SCAN, ("UNWATCH",)]

    @pytest.mark.parametrize(
        ("fence", "written"),
        [
            (
                "push-1",
                [
                    ("MULTI",),
                    ("HDEL", STATE, "push_fence", "push_deadline_ms"),
                    ("EXEC",),
                ],
            ),
            ("push-2", [("UNWATCH",)]),
        ],
    )
    def test_only_the_fence_that_holds_a_push_gives_it_back(
        self, transacted, fence, written
    ):
        transaction = transacted(
            {**FINISHED_HASH, **_hash(push_fence="push-1", push_deadline_ms=1)}
        )

        scan_store.release_push(OWNER, SCAN_ID, fence=fence)

        assert transaction.sent == [*READ_SCAN, *written]


MISCONF = (
    "MISCONF Redis is configured to save RDB snapshots, but it's currently "
    "unable to persist to disk. Commands that may modify the data set are "
    "disabled, because this instance is configured to report errors during "
    "writes if RDB snapshotting fails (stop-writes-on-bgsave-error option). "
    "Please check the Redis logs for details about the RDB error."
)
MISCONF_ON_REDIS_6 = (
    "MISCONF Redis is configured to save RDB snapshots, but it is currently "
    "not able to persist on disk. Commands that may modify the data set are "
    "disabled, because this instance is configured to report errors during "
    "writes if RDB snapshotting fails (stop-writes-on-bgsave-error option). "
    "Please check the Redis logs for details about the RDB error."
)
NOREPLICAS = "NOREPLICAS Not enough good replicas to write."
READONLY = "You can't write against a read only replica."
REFUSED_WRITES = [
    redis.ResponseError(MISCONF),
    redis.ResponseError(MISCONF_ON_REDIS_6),
    redis.ResponseError(NOREPLICAS),
    redis.ReadOnlyError(READONLY),
]
"""What redis-py raised for a write refused to a plain command, on a real Redis
6 and 8: ``MISCONF`` in either one's words, ``NOREPLICAS``, and ``READONLY``,
which keeps its code only as its exception type."""
FAULTS = [
    redis.ResponseError(
        "WRONGTYPE Operation against a key holding the wrong kind of value"
    ),
    redis.ResponseError("unknown command 'MISCONF', with args beginning with: "),
    redis.ResponseError("value is not an integer or out of range: -READONLY "),
    redis.OutOfMemoryError("command not allowed when used memory > 'maxmemory'."),
]
"""Errors that are the call's own fault, or that no retry of it is known to
get past, with two that only mention a refusal's code."""
IN_A_TRANSACTION = (
    f"Command # 1 (HSET {STATE} status ready...) of pipeline caused error: "
)
DISCARDED = "Transaction discarded because of: "
REFUSED_TRANSACTIONS = [
    (redis.ResponseError(IN_A_TRANSACTION + MISCONF), MISCONF),
    (redis.ResponseError(IN_A_TRANSACTION + MISCONF_ON_REDIS_6), MISCONF_ON_REDIS_6),
    (redis.ResponseError(IN_A_TRANSACTION + NOREPLICAS), NOREPLICAS),
    (redis.ReadOnlyError(IN_A_TRANSACTION + READONLY), READONLY),
    (ExecAbortError(DISCARDED + MISCONF), DISCARDED + MISCONF),
    (ExecAbortError(DISCARDED + NOREPLICAS), DISCARDED + NOREPLICAS),
    (
        ExecAbortError(DISCARDED + "READONLY " + READONLY),
        DISCARDED + "READONLY " + READONLY,
    ),
]
"""What redis-py raised for a write a transaction met refused, on a real Redis
6.0 and 8, and the words a ``WritesRefusedError`` keeps of it. Redis refuses
the first queued write and discards the transaction, and redis-py raises that
write's error after the command it echoes, cut at 100 characters: the key,
with the owner and the scan ID, and as much of what it writes as fits. A
refusal that starts after the writes were queued discards the transaction at
EXEC instead, an ``ExecAbortError`` whatever the refusal, ``READONLY``
included."""
TRANSACTION_FAULTS = [
    redis.ResponseError(
        "Command # 1 (HSET a-string f x of pipeline caused error: MISCONF y) of "
        "pipeline caused error: WRONGTYPE Operation against a key holding the "
        "wrong kind of value"
    ),
    ExecAbortError("Transaction discarded because of previous errors."),
]
"""A transaction's own faults: a command whose echo, which holds what it
writes, only quotes a refusal's code, and a discarded transaction that names no
refusal."""


class TestRefusedWrites:
    """A write Redis refuses for now is told apart from a call that is at fault."""

    @pytest.mark.parametrize("error", REFUSED_WRITES)
    def test_a_refused_write_is_raised_as_such_by_a_command(self, error):
        """In Redis's own words, which a plain command's error is."""
        client = MagicMock()
        client.set.side_effect = error
        client.delete.side_effect = error
        with patch("receipts.scan_store.get_redis_connection", return_value=client):
            with pytest.raises(WritesRefusedError) as raised:
                scan_store.set_push_token(OWNER, "ExponentPushToken[a]")
            with pytest.raises(WritesRefusedError):
                scan_store.forget_push_token(OWNER)

        assert raised.value.__cause__ is error
        assert str(raised.value) == str(error)

    @pytest.mark.parametrize("error", FAULTS)
    def test_any_other_answer_to_a_command_is_raised_as_it_is(self, error):
        client = MagicMock()
        client.set.side_effect = error
        with (
            patch("receipts.scan_store.get_redis_connection", return_value=client),
            pytest.raises(redis.ResponseError) as raised,
        ):
            scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value is error

    @pytest.mark.parametrize(("error", "words"), REFUSED_TRANSACTIONS)
    def test_a_refused_write_is_raised_as_such_by_a_transaction(
        self, transacted, error, words
    ):
        """In Redis's own words: the command redis-py echoes before them is
        left out, and with it the owner, the scan ID and what was written,
        since the error is logged."""
        transacted(b"ExponentPushToken[a]", faults={"EXEC": [error]})

        with pytest.raises(WritesRefusedError) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value.__cause__ is error
        assert str(raised.value) == words
        assert OWNER not in str(raised.value)
        assert SCAN_ID not in str(raised.value)

    @pytest.mark.parametrize("error", FAULTS + TRANSACTION_FAULTS)
    def test_any_other_answer_to_a_transaction_is_raised_as_it_is(
        self, transacted, error
    ):
        transacted(b"ExponentPushToken[a]", faults={"EXEC": [error]})

        with pytest.raises(redis.ResponseError) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value is error

    @pytest.mark.parametrize(
        "error", [redis.ConnectionError("reset"), redis.TimeoutError("slow")]
    )
    def test_a_redis_that_cannot_be_reached_is_raised_as_it_is(self, error):
        """By a command; a transaction's are in ``TestTransactions``."""
        client = MagicMock()
        client.set.side_effect = error
        with (
            patch("receipts.scan_store.get_redis_connection", return_value=client),
            pytest.raises(type(error)) as raised,
        ):
            scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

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

    def test_a_dead_token_is_forgotten_in_a_transaction(self, transacted):
        transaction = transacted(b"ExponentPushToken[a]")

        scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert transaction.sent == [
            ("WATCH", TOKEN),
            ("GET", TOKEN),
            ("MULTI",),
            ("DEL", TOKEN),
            ("EXEC",),
        ]

    @pytest.mark.parametrize("stored", [b"ExponentPushToken[b]", None])
    def test_another_token_or_none_is_left_alone(self, transacted, stored):
        """The phone registered another token since, or forgot it: nothing is
        written, and no EXEC is sent."""
        transaction = transacted(stored)

        scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert transaction.sent == [("WATCH", TOKEN), ("GET", TOKEN), ("UNWATCH",)]


def _get(client, key):
    return client.get(key)


def _changed():
    """What redis-py raises when EXEC answers nil: the key changed since the
    watch, and nothing was applied."""
    return redis.WatchError("Watched variable changed.")


class TestTransactions:
    """What ``_transact`` sends, and what it does about another client, a
    failed connection and a connection redis-py could replace."""

    @pytest.mark.parametrize(
        ("writes", "queued"),
        [
            (Writes(drop=True), [("DEL", STATE)]),
            (
                Writes(put={"status": "queued", "attempts": 0}),
                [("HSET", STATE, {"status": "queued", "attempts": 0})],
            ),
            (
                Writes(remove=("fence", "task_id")),
                [("HDEL", STATE, "fence", "task_id")],
            ),
            (Writes(expire_ms=60_000), [("PEXPIRE", STATE, 60_000)]),
            (
                Writes(
                    drop=True,
                    put={"status": "deleted", "deleted_ms": 7},
                    remove=("fence",),
                    expire_ms=60_000,
                ),
                [
                    ("DEL", STATE),
                    ("HSET", STATE, {"status": "deleted", "deleted_ms": 7}),
                    ("HDEL", STATE, "fence"),
                    ("PEXPIRE", STATE, 60_000),
                ],
            ),
        ],
    )
    def test_writes_are_queued_between_multi_and_exec_in_order(
        self, transacted, writes, queued
    ):
        """DEL, HSET, HDEL, PEXPIRE: a decision's writes are applied in this
        order, all of them or none."""
        transaction = transacted(b"read")

        answer = scan_store._transact(
            STATE, _get, lambda read: Decided(("answer", read), writes)
        )

        assert answer == ("answer", b"read")
        assert transaction.sent == [
            ("WATCH", STATE),
            ("GET", STATE),
            ("MULTI",),
            *queued,
            ("EXEC",),
        ]

    def test_a_decision_with_nothing_to_write_ends_the_watch(self, transacted):
        transaction = transacted(b"read")

        assert scan_store._transact(STATE, _get, lambda read: Decided(read)) == b"read"
        assert transaction.sent == [("WATCH", STATE), ("GET", STATE), ("UNWATCH",)]

    def test_a_key_changed_after_the_read_is_read_and_decided_again(self, transacted):
        """Nothing was applied, so the second decision, on what the key holds
        now, is the call's."""
        transaction = transacted(
            b"ExponentPushToken[a]",
            b"ExponentPushToken[b]",
            faults={"EXEC": [_changed()]},
        )

        scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert transaction.sent == [
            ("WATCH", TOKEN),
            ("GET", TOKEN),
            ("MULTI",),
            ("DEL", TOKEN),
            ("EXEC",),
            ("WATCH", TOKEN),
            ("GET", TOKEN),
            ("UNWATCH",),
        ]

    def test_a_key_that_keeps_changing_is_given_up(self, transacted):
        """After five tries, with nothing written; the error names no key,
        which holds the owner's installation ID."""
        transaction = transacted(
            b"ExponentPushToken[a]", faults={"EXEC": [_changed() for _ in range(5)]}
        )

        with pytest.raises(ContendedError) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert TRANSACTION_TRIES == 5
        assert _reads(transaction) == 5
        assert OWNER not in str(raised.value)

    def test_contention_passes_as_a_redis_that_cannot_be_reached_does(self):
        """The routes answer any ``RedisError`` with "try again later", and
        the tasks retry it (``tasks._STORE_UNAVAILABLE``)."""
        assert issubclass(ContendedError, redis.WatchError)
        assert issubclass(ContendedError, redis.RedisError)

    @pytest.mark.parametrize(
        ("command", "stored"),
        [
            ("GET", b"ExponentPushToken[a]"),
            ("EXEC", b"ExponentPushToken[a]"),
            ("UNWATCH", b"ExponentPushToken[b]"),
        ],
    )
    @pytest.mark.parametrize(
        "error",
        [
            redis.ConnectionError("Connection closed by server."),
            redis.TimeoutError("Timeout reading from socket"),
        ],
    )
    def test_a_connection_that_fails_while_it_watches_is_raised_as_it_is(
        self, transacted, command, stored, error
    ):
        """And never decided again: Redis may have applied the EXEC whose
        reply was lost, and a second decision would read the call's own write
        as another's."""
        transaction = transacted(stored, faults={command: [Dropped(error)]})

        with pytest.raises(type(error)) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value is error
        assert _reads(transaction) == 1
        assert transaction.sent[-1][0] == command

    def test_a_connection_that_fails_at_the_watch_is_raised_as_it_is(self, transacted):
        error = redis.ConnectionError("Connection refused.")
        transaction = transacted(None, faults={"WATCH": [error]})

        with pytest.raises(redis.ConnectionError) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value is error
        assert transaction.sent == [("WATCH", TOKEN)]

    @pytest.mark.parametrize(
        "handled",
        [
            RuntimeError("Expo could not take the push yet"),
            redis.ConnectionError("An earlier connection the caller lost"),
            redis.TimeoutError("An earlier timeout the caller handles"),
        ],
    )
    def test_a_changed_key_is_decided_again_while_the_caller_handles_an_error(
        self, transacted, handled
    ):
        """A changed key's ``WatchError`` carries the exception the caller is
        handling as its context, as Python gives it to any exception raised
        then: ``tasks._send_scan_push`` gives a push back while it handles
        Expo's ``PushTemporaryError``, and a caller may handle a Redis error
        of its own. Neither is a connection that failed while the call
        watched."""
        transaction = transacted(
            b"ExponentPushToken[a]",
            b"ExponentPushToken[b]",
            faults={"EXEC": [_changed()]},
        )

        try:
            raise handled
        except type(handled):
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert _reads(transaction) == 2

    def test_a_connection_that_fails_while_the_caller_handles_another_is_raised(
        self, transacted
    ):
        """The failure the call met is raised, not the one the caller
        handles, and the call is not decided again."""
        error = redis.ConnectionError("Connection closed by server.")
        transaction = transacted(
            b"ExponentPushToken[a]", faults={"EXEC": [Dropped(error)]}
        )

        try:
            raise redis.TimeoutError("An earlier timeout the caller handles")
        except redis.TimeoutError:
            with pytest.raises(redis.ConnectionError) as raised:
                scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert raised.value is error
        assert _reads(transaction) == 1

    @pytest.mark.parametrize(
        "connection",
        [
            Connection(health_check_interval=1, retry_on_timeout=True),
            Connection(health_check_interval=30, retry=Retry(NoBackoff(), -1)),
        ],
    )
    def test_a_connection_redis_py_may_replace_is_refused(self, transacted, connection):
        """It checks its health and retries, so redis-py answers a failed
        check by sending the next command on a new connection, which watches
        nothing. Nothing is read, and the error says what to change."""
        transaction = transacted(b"ExponentPushToken[a]", connection=connection)

        with pytest.raises(ImproperlyConfigured) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert transaction.sent == [("WATCH", TOKEN)]
        assert "health_check_interval" in str(raised.value)
        assert "retry_on_timeout" in str(raised.value)
        assert "REDIS_URL" in str(raised.value)

    @pytest.mark.parametrize(
        "connection",
        [Connection(health_check_interval=1), Connection(retry_on_timeout=True)],
    )
    def test_a_health_check_or_a_retry_alone_is_kept(self, transacted, connection):
        """Either way a failed connection is raised while it watches."""
        transaction = transacted(b"ExponentPushToken[a]", connection=connection)

        scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert ("EXEC",) in transaction.sent

    def test_the_projects_cache_builds_connections_that_stay_watched(self):
        """As the settings build them, ``REDIS_URL`` included. Making a
        connection reaches no Redis."""
        connection = get_redis_connection().connection_pool.make_connection()

        scan_store._refuse_replaceable(connection)


def _opened(watching):
    """A transaction holding a pooled connection, still watching or not."""
    pool = MagicMock()
    transaction = scan_store._Transaction(
        MagicMock(connection_pool=pool, response_callbacks={})
    )
    connection = MagicMock()
    transaction.connection = connection
    transaction.watching = watching
    return transaction, pool, connection


class TestTransactionReset:
    """Ending a transaction never talks to Redis, so a Redis that stalled is
    not waited for again (see ``test_a_redis_that_stalls_...``)."""

    def test_a_connection_that_still_watches_is_closed_not_unwatched(self):
        """Closing it ends its watch on the server."""
        transaction, pool, connection = _opened(watching=True)

        transaction.reset()

        connection.disconnect.assert_called_once_with()
        connection.send_command.assert_not_called()
        pool.release.assert_called_once_with(connection)
        assert (transaction.connection, transaction.watching) == (None, False)

    def test_a_connection_done_watching_goes_back_to_the_pool_open(self):
        transaction, pool, connection = _opened(watching=False)

        transaction.reset()

        connection.disconnect.assert_not_called()
        connection.send_command.assert_not_called()
        pool.release.assert_called_once_with(connection)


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
        """A transaction meets the refusal at its first queued write, after
        its reads, which discards it, so it has changed nothing by then. A
        call with nothing to write is answered as ever."""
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


@contextmanager
def _on_read(before=None, after=None, read="_token"):
    """Act around every read a transaction makes with ``read``, a reader of
    ``scan_store``: the push token's by default.

    ``before`` and ``after`` get the transaction, whose commands go out on its
    own watching connection, and run around the real read. Yields what was
    read, one per try, including the reads of any call ``after`` makes.
    """
    reader = getattr(scan_store, read)
    values = []

    def reading(client, key):
        if before is not None:
            before(client)
        value = reader(client, key)
        values.append(value)
        if after is not None:
            after(client)
        return value

    with patch.object(scan_store, read, reading):
        yield values


@contextmanager
def _exec_reply_lost():
    """Lose Redis's reply to the ``EXEC`` of a transaction that is about to
    write, as a connection that fails while it reads that reply does.

    Yields ``lose(transaction)``, to call on the transaction once it has
    read, and the replies lost. The watching connection reads the reply
    (so Redis has applied the transaction) and puts it aside, then waits on
    the socket for it as for a reply that never came, which times out: the
    error is redis-py's own, raised where it reads the reply, and handled by
    redis-py as it handles any. The connection is given its reads back at
    once, and in any case when the block ends, since the pool keeps it.
    """
    replies = []
    patched = []

    def lose(transaction):
        connection = transaction.connection
        read = connection.read_response

        def reading(*args, **kwargs):
            reply = read(*args, **kwargs)
            if not isinstance(reply, list):
                return reply
            del connection.read_response
            replies.append(reply)
            return read(timeout=0.05)

        connection.read_response = reading
        patched.append(connection)

    try:
        yield lose, replies
    finally:
        for connection in patched:
            vars(connection).pop("read_response", None)


def _once(act):
    """``act`` around the first read only, also when ``act`` reads itself."""
    acted = False

    def acting(transaction):
        nonlocal acted
        if not acted:
            acted = True
            act(transaction)

    return acting


def _transactions_run(server):
    """How many MULTI and EXEC commands the server took or rejected so far."""
    stats = server.info("commandstats")
    return {
        command: stats.get(f"cmdstat_{command}", {}).get("calls", 0)
        + stats.get(f"cmdstat_{command}", {}).get("rejected_calls", 0)
        for command in ("multi", "exec")
    }


@contextmanager
def _cache_with(**options):
    """The scan store on the test Redis, through connections built with
    ``options``, as ``REDIS_URL``'s query can give them. The URL differs from
    every other test's, so django-redis builds it a pool of its own."""
    parts = urlsplit(REDIS_TEST_URL)
    query = "&".join(filter(None, [parts.query, urlencode(options)]))
    location = parts._replace(query=query).geturl()
    caches = {"default": {**settings.CACHES["default"], "LOCATION": location}}
    with override_settings(CACHES=caches):
        yield


@pytest.mark.redis
class TestTransactionsOnRedis:
    """What can come between a transaction's read and its write: another
    client, a dropped connection, a Redis that stalls. The transaction is the
    push token's compare-and-delete, whose read acts at that moment. A stall
    is also put in the way of ``lookup``'s one reading."""

    def test_a_token_registered_between_the_read_and_the_write_is_kept(self, redis_db):
        """The phone's new token changes the key, so Redis applies none of
        the delete, and the call reads the new token and keeps it."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[old]")
        registered = False

        def register_once(_transaction):
            nonlocal registered
            if not registered:
                registered = True
                scan_store.set_push_token(OWNER, "ExponentPushToken[new]")

        with _on_read(after=register_once) as tokens:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[old]")

        assert tokens == ["ExponentPushToken[old]", "ExponentPushToken[new]"]
        assert scan_store.push_token(OWNER) == "ExponentPushToken[new]"

    def test_a_token_registered_while_the_caller_handles_a_timeout_is_kept(
        self, redis_db
    ):
        """redis-py raises the changed key's ``WatchError`` outside any
        handler of its own, so its context is the timeout the caller handles,
        which is no failure of this call's connection: the call reads the new
        token and keeps it, as it does when the caller handles nothing."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[old]")

        def register(_transaction):
            scan_store.set_push_token(OWNER, "ExponentPushToken[new]")

        try:
            raise redis.TimeoutError("An earlier timeout the caller handles")
        except redis.TimeoutError:
            with _on_read(after=_once(register)) as tokens:
                scan_store.forget_push_token(OWNER, "ExponentPushToken[old]")

        assert tokens == ["ExponentPushToken[old]", "ExponentPushToken[new]"]
        assert scan_store.push_token(OWNER) == "ExponentPushToken[new]"

    def test_a_watching_connection_killed_after_the_read_writes_nothing(self, redis_db):
        """Only that connection is killed. The failure is raised, and the call
        is not decided again: for all it knows, its EXEC was applied and only
        the reply was lost."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        def kill(transaction):
            redis_db.client_kill_filter(_id=transaction.client_id())

        with _on_read(after=kill) as tokens, pytest.raises(redis.ConnectionError):
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert tokens == ["ExponentPushToken[a]"]
        assert scan_store.push_token(OWNER) == "ExponentPushToken[a]"

    def test_a_token_that_keeps_changing_is_given_up_with_nothing_written(
        self, redis_db
    ):
        """Another client sets it again after every read: the same token,
        which still changes the key."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        def set_again(_transaction):
            scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        with _on_read(after=set_again) as tokens, pytest.raises(ContendedError):
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert tokens == ["ExponentPushToken[a]"] * 5
        assert scan_store.push_token(OWNER) == "ExponentPushToken[a]"

    @pytest.mark.parametrize("code", REFUSALS)
    def test_nothing_to_write_is_answered_while_redis_refuses_writes(
        self, redis_db, refusing_writes, code
    ):
        """The call sends no MULTI and no EXEC, which Redis counts, so it
        meets no refusal."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[new]")
        before = _transactions_run(redis_db)

        with refusing_writes(code):
            scan_store.forget_push_token(OWNER, "ExponentPushToken[old]")

        assert _transactions_run(redis_db) == before
        assert scan_store.push_token(OWNER) == "ExponentPushToken[new]"

    @pytest.mark.parametrize(
        ("code", "words"),
        [
            ("NOREPLICAS", "NOREPLICAS Not enough good replicas to write."),
            ("READONLY", "You can't write against a read only replica."),
        ],
    )
    def test_a_refused_write_keeps_only_redis_s_own_words(
        self, redis_db, refusing_writes, code, words
    ):
        """redis-py's error echoes the refused command, the key with the
        owner's installation ID in it, and keeps ``READONLY`` only as its
        type."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        with refusing_writes(code), pytest.raises(WritesRefusedError) as raised:
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert str(raised.value) == words
        assert OWNER in str(raised.value.__cause__)

    @pytest.mark.parametrize(
        ("stalls", "stored", "reads"),
        [
            ("at the read", "ExponentPushToken[a]", 0),
            ("at the EXEC", "ExponentPushToken[a]", 1),
            ("at the UNWATCH", "ExponentPushToken[b]", 1),
        ],
    )
    def test_a_redis_that_stalls_fails_the_call_in_one_socket_timeout(
        self, redis_db, pause_redis, stalls, stored, reads
    ):
        """As a single command does, and as the app's upload time limit counts.
        redis-py's own pipeline waited three timeouts here, connecting again
        after the first only to unwatch a connection that had failed. The
        pause lasts three timeouts, so a second wait would show: it adds a
        whole timeout, so the call ends within two only if it waited once,
        which leaves the test most of a timeout for a slow machine."""
        timeout = 0.5
        scan_store.set_push_token(OWNER, stored)
        paused_at = []

        def stall(_transaction):
            pause_redis(3 * timeout)
            paused_at.append(time.monotonic())

        around = {"before": stall} if stalls == "at the read" else {"after": stall}
        with (
            _cache_with(socket_timeout=timeout, socket_connect_timeout=timeout),
            _on_read(**around) as tokens,
        ):
            with pytest.raises(redis.TimeoutError):
                scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")
            waited = time.monotonic() - paused_at[0]

        assert timeout <= waited < 2 * timeout
        assert len(tokens) == reads
        assert scan_store.push_token(OWNER) == stored

    def test_a_redis_that_stalls_fails_a_lookup_in_one_socket_timeout(
        self, redis_db, pause_redis
    ):
        """``lookup`` reads in one ``MULTI``/``EXEC`` and watches nothing, so
        nothing is sent after its reply times out. A second wait would add a
        whole timeout, as for a transaction."""
        timeout = 0.5
        _accept_real()

        with _cache_with(socket_timeout=timeout, socket_connect_timeout=timeout):
            assert _lookup_real()[0].status == "queued"
            pause_redis(3 * timeout)
            paused_at = time.monotonic()
            with pytest.raises(redis.TimeoutError):
                _lookup_real()
            waited = time.monotonic() - paused_at

        assert timeout <= waited < 2 * timeout

    def test_a_connection_redis_py_may_replace_is_refused(self, redis_db):
        """A health check with a retry, as a ``REDIS_URL`` query can ask for:
        redis-py would answer a failed check by sending the transaction on a
        new connection that watches nothing."""
        scan_store.set_push_token(OWNER, "ExponentPushToken[a]")

        with (
            _cache_with(health_check_interval=1, retry_on_timeout="true"),
            _on_read() as tokens,
            pytest.raises(ImproperlyConfigured),
        ):
            scan_store.forget_push_token(OWNER, "ExponentPushToken[a]")

        assert tokens == []
        assert scan_store.push_token(OWNER) == "ExponentPushToken[a]"


EXPIRY_LEAD_MS = 500
"""How long a scan has left to live when the call that outlives it starts.
The call's first read must still find the scan, and a slow machine can pause
between two statements, so the lead is as long a pause as the stall tests
allow for."""


def _until_removed(server):
    """Wait until Redis has removed the expired scan, the only key there.

    ``DBSIZE`` counts a key until Redis removes it, and removes nothing
    itself, so the scan is waited for without being read: Redis's own active
    expiry removes it, as it does a key nobody reads.
    """
    deadline = time.monotonic() + 5
    while server.dbsize():
        assert time.monotonic() < deadline, "Redis kept the expired scan for 5 s"
        time.sleep(0.01)


def _redis_ms(server):
    """Redis's clock in milliseconds, the one a key's expiry follows."""
    seconds, microseconds = server.time()
    return seconds * 1000 + microseconds // 1000


FILLER_KEYS = 20_000
"""Keys besides the scan that expire, in an hour. Redis's active expiry looks
at about twenty keys with an expiry ten times a second, so among these it
reaches the scan in the few milliseconds the scan is expired before the
``EXEC`` about once in ten thousand runs, where it reached it at once as the
only one. Filling them takes about a tenth of a second."""


def _fill(server):
    with server.pipeline(transaction=False) as filling:
        for number in range(FILLER_KEYS):
            filling.set(f"filler:{number}", "", px=3_600_000)
        filling.execute()


@pytest.mark.redis
class TestScanTransactionsOnRedis:
    """What comes between a scan call's read and its write on the real Redis:
    another call on the same scan, the scan's expiry, or a lost reply."""

    def test_a_scan_claimed_between_the_read_and_the_write_stays_claimed(
        self, redis_db
    ):
        """Another message's claim changes the scan, so Redis applies none of
        this one's, which reads the scan again and finds it taken: the claim
        is counted once, and only the other message reads the scan."""
        _accept_real()
        meanwhile = []

        def another_message_claims(_transaction):
            meanwhile.append(_claim(task_id="task-2", fence="fence-2"))

        with _on_read(
            after=_once(another_message_claims), read="_served_scan"
        ) as scans:
            lost = _claim()

        assert meanwhile == [
            Claim(
                fence="fence-2",
                attempts=1,
                photo_url=PHOTO_URL,
                photo_id=PHOTO_ID,
                captured_at=CAPTURED_AT,
            )
        ]
        assert lost is None
        assert [scan.fields["status"] for scan in scans] == [
            "queued",
            "queued",
            "processing",
        ]
        state = redis_db.hgetall(STATE)
        assert (state[b"fence"], state[b"task_id"], state[b"attempts"]) == (
            b"fence-2",
            b"task-2",
            b"1",
        )

    def test_a_scan_deleted_between_the_read_and_the_write_stays_deleted(
        self, redis_db
    ):
        """The phone's delete changes the scan, so Redis applies none of the
        commit, which reads the scan again, finds the tombstone, and loses.
        The delete's own read, of the scan still processing, comes between
        the commit's two."""
        _accept_real()
        _claim()
        meanwhile = []

        def the_phone_deletes(_transaction):
            meanwhile.append(scan_store.delete(OWNER, SCAN_ID))

        with _on_read(after=_once(the_phone_deletes), read="_scan") as scans:
            committed = scan_store.commit(
                OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
            )

        assert meanwhile == [Discarded("processing", PHOTO_ID)]
        assert committed is False
        assert [scan.fields["status"] for scan in scans] == [
            "processing",
            "processing",
            "deleted",
        ]
        assert redis_db.hgetall(STATE).keys() == {b"status", b"deleted_ms"}
        assert redis_db.pttl(STATE) > 0

    def test_a_scan_committed_between_a_delete_s_read_and_its_write_keeps_its_photo(
        self, redis_db
    ):
        """The worker's commit changes the scan, so Redis applies none of the
        delete, which reads the scan again and says it was ready: the caller
        keeps a receipt's photo, which the first read, of a scan still
        processing, would have had it destroy."""
        _accept_real()
        _claim()
        meanwhile = []

        def the_worker_commits(_transaction):
            meanwhile.append(
                scan_store.commit(
                    OWNER, SCAN_ID, fence="fence-1", status="ready", receipt_json="{}"
                )
            )

        with _on_read(after=_once(the_worker_commits), read="_served_scan") as scans:
            discarded = scan_store.delete(OWNER, SCAN_ID)

        assert meanwhile == [True]
        assert discarded == Discarded("ready", PHOTO_ID)
        assert [scan.fields["status"] for scan in scans] == ["processing", "ready"]
        assert redis_db.hgetall(STATE).keys() == {b"status", b"deleted_ms"}

    def test_the_second_of_two_uploads_of_a_photo_is_a_replay(self, redis_db):
        """Both found the ID new and hosted the photo. The first one's accept
        changes the reservation between the second's read and its write, so
        Redis applies none of the second's, which reads the scan again and
        answers a replay: the scan keeps the first upload's photo, and the
        second upload destroys its own."""
        assert _recognise_real() is None
        first_url = "https://res.cloudinary.com/demo/image/upload/v1/first.jpg"
        meanwhile = []

        def the_first_upload_accepts(_transaction):
            meanwhile.append(
                scan_store.accept(
                    OWNER,
                    SCAN_ID,
                    digest="digest-1",
                    photo_url=first_url,
                    photo_id="first",
                    captured_at=CAPTURED_AT,
                    captured_label=None,
                )
            )

        with _on_read(
            after=_once(the_first_upload_accepts), read="_served_scan"
        ) as scans:
            second = _accept_real()

        queued = ScanRecord("queued", CAPTURED_AT, None)
        assert meanwhile == [Accepted(queued, created=True, needs_message=True)]
        assert second == Accepted(queued, created=False, needs_message=True)
        assert [scan.fields.get("status") for scan in scans] == [None, None, "queued"]
        state = redis_db.hgetall(STATE)
        assert (state[b"photo_url"], state[b"photo_id"]) == (
            first_url.encode(),
            b"first",
        )

    def test_an_accept_whose_reply_was_lost_stores_the_scan_once(self, redis_db):
        """Redis applied it, and only the reply was lost, which redis-py
        raises as a ``WatchError``. Decided again, the accept would read the
        scan it stored as another upload's and answer a replay, and the
        upload would destroy that scan's photo. The failure is raised
        instead, after one decision, and the upload's retry is the replay.

        This pins redis-py's own handling of a connection that fails while
        it reads ``EXEC``'s reply, on every upgrade (``_exec_reply_lost``)."""
        assert _recognise_real() is None

        with (
            _exec_reply_lost() as (lose_the_reply, replies),
            _on_read(after=_once(lose_the_reply), read="_served_scan") as scans,
            pytest.raises(redis.TimeoutError),
        ):
            _accept_real()

        assert replies == [[1, 8, 1]], "Redis deleted the reservation, set 8 fields"
        assert [scan.fields.get("status") for scan in scans] == [None]
        state = redis_db.hgetall(STATE)
        assert (state[b"status"], state[b"photo_id"]) == (b"queued", PHOTO_ID.encode())
        assert _recognise_real() == Accepted(
            ScanRecord("queued", CAPTURED_AT, None), created=False, needs_message=True
        )

    def test_a_scan_that_expires_before_its_message_is_recorded_stays_gone(
        self, redis_db
    ):
        """Redis removes the scan once it has expired, which changes the
        watched key, so Redis applies none of the confirm, which would have
        made a hash of ``enqueued_ms`` alone, with no expiry, for good. Read
        again, the scan is unknown."""
        _accept_real()
        redis_db.pexpire(STATE, EXPIRY_LEAD_MS)

        def outlive_the_scan(_transaction):
            _until_removed(redis_db)

        with (
            _on_read(after=_once(outlive_the_scan), read="_scan") as scans,
            pytest.raises(KeyError),
        ):
            _confirm_real()

        assert [scan.fields.get("status") for scan in scans] == ["queued", None]
        assert redis_db.pttl(STATE) == -2

    def test_a_push_claimed_between_the_read_and_the_write_stays_claimed(
        self, finished_scan
    ):
        """The other run's claim changes the scan, so Redis applies none of
        this one's, which reads the scan again and finds the push held."""
        meanwhile = []

        def another_run_claims(_transaction):
            meanwhile.append(_claim_push(fence="push-2"))

        with _on_read(after=_once(another_run_claims), read="_scan") as scans:
            held = _claim_push(fence="push-1")

        assert meanwhile == [FINISHED]
        assert isinstance(held, PushHeld)
        assert [scan.fields.get("push_fence") for scan in scans] == [
            None,
            None,
            "push-2",
        ]
        assert finished_scan.hget(STATE, "push_fence") == b"push-2"

    def test_a_scan_that_expires_between_the_read_and_the_write_stays_gone(
        self, finished_scan
    ):
        """Redis removes the scan once it has expired, which changes the
        watched key, so Redis applies none of the write, which would have made
        a hash of the push's fields with no expiry, for good. Read again, the
        scan is gone, and nothing is written. Every release the store
        supports refuses a write to a watched key it removed, so this is not
        what sets the minimum Redis: the next test pins that."""
        finished_scan.pexpire(STATE, EXPIRY_LEAD_MS)

        def outlive_the_scan(_transaction):
            _until_removed(finished_scan)

        with _on_read(after=_once(outlive_the_scan), read="_scan") as scans:
            scan_store.commit_push(OWNER, SCAN_ID)

        assert [scan.fields.get("status") for scan in scans] == ["ready", None]
        assert finished_scan.pttl(STATE) == -2

    def test_a_scan_expired_but_still_in_memory_at_the_write_stays_gone(self, redis_db):
        """The case that sets the minimum Redis. The claim reads the queued
        scan, which then expires, on Redis's clock, while Redis still holds
        it: nothing reads it, and Redis's active expiry does not reach it
        among ``FILLER_KEYS`` others (``DBSIZE``, which removes nothing,
        still counts it). A supported Redis refuses an ``EXEC`` whose watched
        key has expired, so the claim reads again and finds nothing. 6.2.0
        to 6.2.4 and 6.0.8 to 6.0.14 were measured to apply it: the claim's
        write makes the scan again as a hash of the claim's fields, with no
        photo and no expiry, and the claim answers a ``Claim``."""
        _fill(redis_db)
        _accept_real()
        ends_ms = _redis_ms(redis_db) + EXPIRY_LEAD_MS
        redis_db.pexpireat(STATE, ends_ms)
        in_memory = []

        def outlive_the_scan(_transaction):
            while _redis_ms(redis_db) <= ends_ms:
                time.sleep(0.005)
            in_memory.append(redis_db.dbsize())

        with _on_read(after=_once(outlive_the_scan), read="_served_scan") as scans:
            claimed = _claim()

        assert in_memory == [FILLER_KEYS + 1], "Redis removed the scan before EXEC"
        assert claimed is None
        assert [scan.fields.get("status") for scan in scans] == ["queued", None]
        assert redis_db.pttl(STATE) == -2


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
