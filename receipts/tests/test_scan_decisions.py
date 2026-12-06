"""What the scan store decides, with no Redis: each call's answer and writes.

Every row is worked out by hand from what the call must do, one row per
branch. What a transaction does with a decision (the watch, a key changed
meanwhile, a failed connection) is tested in ``test_scan_store.py``.
"""

import pytest

from receipts.scan_decisions import (
    Decided,
    FinishedScan,
    PushHeld,
    Scan,
    Writes,
    claim_push,
    commit_push,
    forget_token,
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


def _scan(**fields):
    return Scan(fields=fields, now_ms=NOW)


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
