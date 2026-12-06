"""What the scan store decides, with no Redis: each call's answer and writes.

Every row is worked out by hand from what the call must do, one row per
branch. What a transaction does with a decision (the watch, a key changed
meanwhile, a failed connection) is tested in ``test_scan_store.py``.
"""

import pytest

from receipts.scan_decisions import Decided, Writes, forget_token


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
