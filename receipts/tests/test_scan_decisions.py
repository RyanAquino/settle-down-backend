"""What the scan store decides, with no Redis: each call's answer and writes.

Every row is worked out by hand from what the call must do, one row per
branch. What a transaction does with a decision (the watch, a key changed
meanwhile, a failed connection) is tested in ``test_scan_store.py``.
"""

import pytest

from receipts.scan_decisions import (
    AlreadyFinished,
    Claim,
    Decided,
    FinishedScan,
    Held,
    PushHeld,
    Scan,
    ServedScan,
    Writes,
    claim,
    claim_push,
    commit,
    commit_push,
    forget_token,
    release,
    release_push,
)

NOW = 1_000_000
"""Redis's clock as every row reads it, in milliseconds."""
HOLD = 360_000
"""How long a claim lasts: the hard time limit (300 s) plus a minute."""
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"
FINISHED = {"status": "ready", "captured_at": CAPTURED_AT, "result": '{"a": 1}'}
"""A scan that ended ``ready``, whose push nobody has claimed."""
GONE = [
    {},
    {"reserved_ms": "999000"},
    {"status": "deleted", "deleted_ms": "999000"},
]
"""A scan that is unknown or expired, a reservation, and a tombstone."""
GOING = [
    {"status": "queued", "captured_at": CAPTURED_AT},
    {
        "status": "processing",
        "captured_at": CAPTURED_AT,
        "fence": "fence-1",
        "deadline_ms": "1360000",
    },
]
"""A scan still waiting to be read, and one being read."""


PHOTO_URL = "https://res.cloudinary.com/demo/image/upload/v1/abc.jpg"
RUN_ID = "run-1"
"""The run ID of the Redis process that serves every row."""
QUEUED = {
    "status": "queued",
    "digest": "digest-1",
    "photo_url": PHOTO_URL,
    "photo_id": "abc",
    "captured_at": CAPTURED_AT,
    "attempts": "0",
    "created_ms": "999000",
    "redis_run_id": RUN_ID,
}
"""A scan waiting to be read, which the Redis process serving it stored."""
CLAIMED = {
    **QUEUED,
    "status": "processing",
    "attempts": "1",
    "fence": "fence-1",
    "task_id": "task-1",
    "deadline_ms": "1360000",
    "started_ms": "1000000",
}
"""``QUEUED`` claimed once, by ``task-1`` under ``fence-1``, until 1 360 000."""


def _scan(**fields):
    return Scan(fields=fields, now_ms=NOW)


def _served(**fields):
    return ServedScan(fields=fields, now_ms=NOW, run_id=RUN_ID)


def _claim(**fields):
    return claim(_served(**fields), task_id="task-1", fence="fence-2", hold_ms=HOLD)


def _claimed(attempts, photo_id="abc"):
    """What claiming a scan under ``fence-2`` for ``task-1`` decides."""
    return Decided(
        Claim("fence-2", attempts, PHOTO_URL, photo_id, CAPTURED_AT),
        Writes(
            put={
                "attempts": attempts,
                "status": "processing",
                "fence": "fence-2",
                "task_id": "task-1",
                "deadline_ms": 1_360_000,
                "started_ms": 1_000_000,
            }
        ),
    )


class TestForgetToken:
    """A token Expo said is dead is forgotten only while it is still the one
    stored: the phone may have registered another since."""

    @pytest.mark.parametrize(
        ("stored", "decided"),
        [
            ("ExponentPushToken[dead]", Decided(None, Writes(drop=True))),
            ("ExponentPushToken[new]", Decided(None)),
            (None, Decided(None)),
        ],
    )
    def test_only_the_dead_token_is_forgotten(self, stored, decided):
        assert forget_token(stored, "ExponentPushToken[dead]") == decided


class TestClaimPush:
    """A finished scan's push goes to one fence at a time, until a deadline."""

    @pytest.mark.parametrize(
        "fields",
        [
            *GONE,
            *GOING,
            {**FINISHED, "pushed_ms": "999000"},
            {**FINISHED, "pushed_ms": ""},
            {**FINISHED, "pushed_ms": "999000", "push_fence": "push-1"},
        ],
    )
    def test_no_push_to_send_is_claimed(self, fields):
        """Unknown, a reservation, deleted, still going, or pushed already: a
        ``pushed_ms`` counts even when empty, as it did in Lua."""
        assert claim_push(_scan(**fields), fence="push-1", hold_ms=HOLD) == Decided(
            None
        )

    @pytest.mark.parametrize(
        ("claim", "seconds_left"),
        [
            ({"push_fence": "push-2", "push_deadline_ms": "1359001"}, 360),
            ({"push_fence": "push-2", "push_deadline_ms": "1360000"}, 360),
            ({"push_fence": "push-2", "push_deadline_ms": "1000001"}, 1),
            ({"push_deadline_ms": "1000001"}, 1),
        ],
    )
    def test_a_push_another_fence_holds_is_held_until_its_deadline(
        self, claim, seconds_left
    ):
        """In whole seconds, rounded up; a deadline with no fence is held too."""
        decided = claim_push(_scan(**FINISHED, **claim), fence="push-1", hold_ms=HOLD)

        assert decided == Decided(PushHeld(seconds_left=seconds_left))

    @pytest.mark.parametrize(
        "claim",
        [
            {},
            {"push_fence": "push-2", "push_deadline_ms": "1000000"},
            {"push_fence": "push-2", "push_deadline_ms": "999999"},
            {"push_fence": "push-1", "push_deadline_ms": "1000005"},
            {"push_fence": "push-1", "push_deadline_ms": "999999"},
        ],
    )
    def test_a_push_nobody_else_holds_is_claimed_until_hold_ms_from_now(self, claim):
        """No claim, another fence's at or past its deadline, or this fence's
        own, whose reply was lost: it is handed the scan again, and its
        deadline starts again."""
        decided = claim_push(_scan(**FINISHED, **claim), fence="push-1", hold_ms=HOLD)

        assert decided == Decided(
            FinishedScan("ready", CAPTURED_AT, '{"a": 1}', None),
            Writes(put={"push_fence": "push-1", "push_deadline_ms": 1_360_000}),
        )

    @pytest.mark.parametrize(
        ("fields", "scan"),
        [
            (
                {"status": "needs_review", "captured_at": CAPTURED_AT, "result": ""},
                FinishedScan("needs_review", CAPTURED_AT, "", None),
            ),
            (
                {
                    "status": "unreadable",
                    "captured_at": CAPTURED_AT,
                    "captured_label": "7:05 PM",
                },
                FinishedScan("unreadable", CAPTURED_AT, None, "7:05 PM"),
            ),
            (
                {"status": "failed", "captured_at": CAPTURED_AT},
                FinishedScan("failed", CAPTURED_AT, None, None),
            ),
        ],
    )
    def test_the_claim_hands_over_the_scan_as_it_is(self, fields, scan):
        """Every finished status, with its receipt and label when it has them."""
        decided = claim_push(_scan(**fields), fence="push-1", hold_ms=HOLD)

        assert decided.answer == scan

    def test_a_finished_scan_without_its_capture_time_is_an_error(self):
        """No writer stores one, and ``KeyError`` would read as an unknown scan."""
        with pytest.raises(ValueError, match="captured_at") as raised:
            claim_push(_scan(status="ready"), fence="push-1", hold_ms=HOLD)

        assert not isinstance(raised.value, KeyError)


class TestCommitPush:
    """A push that was sent is recorded on a finished scan, and only there."""

    @pytest.mark.parametrize(
        "fields",
        [
            FINISHED,
            {"status": "needs_review", "captured_at": CAPTURED_AT},
            {"status": "unreadable", "captured_at": CAPTURED_AT},
            {"status": "failed", "captured_at": CAPTURED_AT},
            {**FINISHED, "push_fence": "push-2", "push_deadline_ms": "1360000"},
            {**FINISHED, "pushed_ms": "999000"},
        ],
    )
    def test_a_finished_scan_records_the_push_and_ends_its_claim(self, fields):
        """Whoever holds the claim, and again over an earlier record."""
        assert commit_push(_scan(**fields)) == Decided(
            None,
            Writes(
                put={"pushed_ms": 1_000_000},
                remove=("push_fence", "push_deadline_ms"),
            ),
        )

    @pytest.mark.parametrize("fields", [*GONE, *GOING])
    def test_any_other_scan_is_left_alone(self, fields):
        """An expired scan is not made again with no expiry, and a tombstone
        stays as it is."""
        assert commit_push(_scan(**fields)) == Decided(None)


class TestReleasePush:
    """A push claim is given back only by the fence that holds it."""

    @pytest.mark.parametrize("deadline", ["1360000", "999999"])
    def test_the_fence_that_holds_the_push_gives_it_back(self, deadline):
        """Past its deadline too: nobody else took it yet."""
        fields = {**FINISHED, "push_fence": "push-1", "push_deadline_ms": deadline}

        assert release_push(_scan(**fields), fence="push-1") == Decided(
            None, Writes(remove=("push_fence", "push_deadline_ms"))
        )

    @pytest.mark.parametrize(
        "fields",
        [
            *GONE,
            FINISHED,
            {**FINISHED, "push_fence": "push-2", "push_deadline_ms": "1360000"},
            {**FINISHED, "pushed_ms": "999000"},
        ],
    )
    def test_nothing_else_is_given_back(self, fields):
        """Another fence's claim, no claim, or no scan."""
        assert release_push(_scan(**fields), fence="push-1") == Decided(None)


class TestClaim:
    """A scan is claimed by one message at a time, until a deadline."""

    @pytest.mark.parametrize(
        ("deadline", "seconds_left"),
        [("1359001", 360), ("1360000", 360), ("1000001", 1)],
    )
    def test_this_task_s_live_claim_is_held(self, deadline, seconds_left):
        """A copy of its own message: in whole seconds until the deadline,
        rounded up, and nothing written."""
        decided = _claim(**{**CLAIMED, "deadline_ms": deadline})

        assert decided == Decided(Held(seconds_left=seconds_left))

    @pytest.mark.parametrize(
        "fields",
        [
            {**CLAIMED, "task_id": "task-9", "deadline_ms": "1000001"},
            {k: v for k, v in CLAIMED.items() if k != "task_id"},
        ],
    )
    def test_another_task_s_live_claim_is_not_taken(self, fields):
        assert _claim(**fields) == Decided(None)

    @pytest.mark.parametrize(
        ("fields", "finished"),
        [
            ({**QUEUED, "status": "unreadable"}, AlreadyFinished("unreadable", "abc")),
            ({**QUEUED, "status": "failed"}, AlreadyFinished("failed", "abc")),
            (
                {**QUEUED, "status": "failed", "photo_id": ""},
                AlreadyFinished("failed", ""),
            ),
            (
                {**QUEUED, "status": "failed", "redis_run_id": "run-0"},
                AlreadyFinished("failed", None),
            ),
            (
                {k: v for k, v in QUEUED.items() if k != "redis_run_id"}
                | {"status": "failed"},
                AlreadyFinished("failed", None),
            ),
            ({**QUEUED, "status": "ready"}, AlreadyFinished("ready", None)),
            (
                {**QUEUED, "status": "needs_review"},
                AlreadyFinished("needs_review", None),
            ),
        ],
    )
    def test_a_finished_scan_names_only_a_photo_it_may_destroy(self, fields, finished):
        """One without a receipt, stored by the Redis process serving the
        call (an empty ID is still one), and never a receipt's."""
        assert _claim(**fields) == Decided(finished)

    @pytest.mark.parametrize(
        "fields",
        [*GONE, {**QUEUED, "status": "archived"}, {**QUEUED, "status": "held"}],
    )
    def test_a_scan_that_is_not_waiting_is_not_claimed(self, fields):
        """Unknown, a reservation, deleted, or a status nothing writes."""
        assert _claim(**fields) == Decided(None)

    @pytest.mark.parametrize(
        ("fields", "attempts"),
        [
            (QUEUED, 1),
            ({k: v for k, v in QUEUED.items() if k != "attempts"}, 1),
            ({**CLAIMED, "deadline_ms": "1000000"}, 2),
            ({**CLAIMED, "deadline_ms": "999999"}, 2),
            ({**CLAIMED, "task_id": "task-9", "deadline_ms": "999999"}, 2),
            ({k: v for k, v in CLAIMED.items() if k != "deadline_ms"}, 2),
        ],
    )
    def test_a_waiting_scan_or_a_claim_past_its_deadline_is_claimed(
        self, fields, attempts
    ):
        """Queued, or processing at or past its deadline (whichever task holds
        it) or with none: the claim counts, and lasts ``hold_ms`` from now."""
        assert _claim(**fields) == _claimed(attempts)

    @pytest.mark.parametrize(
        ("fields", "photo_id"),
        [
            ({**QUEUED, "redis_run_id": "run-0"}, None),
            ({k: v for k, v in QUEUED.items() if k != "redis_run_id"}, None),
            ({k: v for k, v in QUEUED.items() if k != "photo_id"}, None),
            ({**QUEUED, "photo_id": ""}, ""),
        ],
    )
    def test_a_claim_names_the_photo_only_of_a_scan_this_process_stored(
        self, fields, photo_id
    ):
        """A restart from an older snapshot may have rolled the scan back."""
        assert _claim(**fields) == _claimed(1, photo_id)

    @pytest.mark.parametrize("name", ["photo_url", "captured_at"])
    def test_a_scan_without_its_photo_or_capture_time_is_an_error(self, name):
        """No writer stores one, and ``KeyError`` would read as an unknown scan."""
        fields = {k: v for k, v in QUEUED.items() if k != name}

        with pytest.raises(ValueError, match=name) as raised:
            _claim(**fields)

        assert not isinstance(raised.value, KeyError)


class TestRelease:
    """A claimed scan goes back to the queue only from the fence that holds it."""

    @pytest.mark.parametrize("deadline", ["1360000", "999999"])
    def test_the_fence_that_holds_a_scan_puts_it_back(self, deadline):
        """Past its deadline too, while nobody took the scan over."""
        decided = release(
            _scan(**{**CLAIMED, "deadline_ms": deadline}), fence="fence-1"
        )

        assert decided == Decided(
            True,
            Writes(
                put={"status": "queued", "enqueued_ms": 1_000_000},
                remove=("fence", "deadline_ms", "task_id"),
            ),
        )

    @pytest.mark.parametrize(
        "fields",
        [
            *GONE,
            QUEUED,
            {**QUEUED, "fence": "fence-1"},
            {**CLAIMED, "fence": "fence-2"},
            {**QUEUED, "status": "ready", "committed_fence": "fence-1"},
        ],
    )
    def test_a_lost_claim_puts_nothing_back(self, fields):
        """Another fence holds the scan, it is not being read, or it is gone."""
        assert release(_scan(**fields), fence="fence-1") == Decided(False)


class TestCommit:
    """An outcome is recorded once, by the fence that holds the scan."""

    @pytest.mark.parametrize(
        ("status", "receipt_json", "stored"),
        [
            ("ready", '{"a": 1}', {"result": '{"a": 1}'}),
            ("needs_review", '{"a": 1}', {"result": '{"a": 1}'}),
            ("unreadable", None, {}),
            ("failed", "", {}),
        ],
    )
    def test_the_fence_that_holds_a_scan_records_its_outcome(
        self, status, receipt_json, stored
    ):
        """With its receipt, when it has one, kept ``ttl_ms`` from now."""
        decided = commit(
            _scan(**CLAIMED),
            fence="fence-1",
            status=status,
            receipt_json=receipt_json,
            ttl_ms=60_000,
        )

        assert decided == Decided(
            True,
            Writes(
                put={
                    "status": status,
                    "finished_ms": 1_000_000,
                    "committed_fence": "fence-1",
                    **stored,
                },
                remove=("fence", "deadline_ms", "task_id"),
                expire_ms=60_000,
            ),
        )

    @pytest.mark.parametrize(
        "fields",
        [
            {**QUEUED, "status": "ready", "committed_fence": "fence-1"},
            {**CLAIMED, "fence": "fence-2", "committed_fence": "fence-1"},
            {**CLAIMED, "committed_fence": "fence-1"},
        ],
    )
    def test_a_commit_this_fence_made_is_acknowledged_again(self, fields):
        """Its reply was lost. Checked before the status and the fence, so
        even a scan still processing under this fence is not written again,
        and it is answered while Redis refuses writes."""
        decided = commit(
            _scan(**fields),
            fence="fence-1",
            status="ready",
            receipt_json="{}",
            ttl_ms=60_000,
        )

        assert decided == Decided(True)

    @pytest.mark.parametrize(
        "fields",
        [
            *GONE,
            QUEUED,
            {**CLAIMED, "fence": "fence-2"},
            {**QUEUED, "status": "ready", "committed_fence": "fence-2"},
        ],
    )
    def test_a_lost_claim_records_nothing(self, fields):
        """Another fence took the scan or committed it, it was never claimed,
        or it is gone: a tombstone has no ``committed_fence``."""
        decided = commit(
            _scan(**fields),
            fence="fence-1",
            status="ready",
            receipt_json="{}",
            ttl_ms=60_000,
        )

        assert decided == Decided(False)
