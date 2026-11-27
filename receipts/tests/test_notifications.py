"""The push copy for a finished background scan, pinned string for string."""

import pytest

from receipts.notifications import capture_time, scan_result_message

SCAN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CAPTURED_AT = "2026-11-28T19:05:42.123+09:00"


@pytest.mark.parametrize(
    ("status", "en_shop_name", "jp_shop_name", "title", "body"),
    [
        (
            "ready",
            "Sample Mart",
            "サンプルマート",
            "Receipt ready",
            "Your Sample Mart receipt is ready to split.",
        ),
        (
            "ready",
            "",
            "",
            "Receipt ready",
            "Your receipt from 19:05 is ready to split.",
        ),
        (
            "needs_review",
            "Sample Mart",
            "サンプルマート",
            "Check the discounts",
            "Check the discounts on your Sample Mart receipt before splitting.",
        ),
        (
            "needs_review",
            "",
            "",
            "Check the discounts",
            "Check the discounts on your receipt from 19:05 before splitting.",
        ),
        (
            "unreadable",
            "Sample Mart",
            "サンプルマート",
            "Couldn’t read receipt",
            "Couldn’t read your receipt from 19:05. Tap to retake the photo.",
        ),
        (
            "unreadable",
            None,
            None,
            "Couldn’t read receipt",
            "Couldn’t read your receipt from 19:05. Tap to retake the photo.",
        ),
        (
            "failed",
            "Sample Mart",
            "サンプルマート",
            "Couldn’t finish scanning",
            "Couldn’t finish your receipt from 19:05. Tap to try again.",
        ),
        (
            "failed",
            None,
            None,
            "Couldn’t finish scanning",
            "Couldn’t finish your receipt from 19:05. Tap to try again.",
        ),
    ],
)
def test_every_outcome_says_what_happened(
    status, en_shop_name, jp_shop_name, title, body
):
    message = scan_result_message(
        scan_id=SCAN_ID,
        status=status,
        captured_at=CAPTURED_AT,
        en_shop_name=en_shop_name,
        jp_shop_name=jp_shop_name,
    )

    assert (message.title, message.body) == (title, body)
    assert message.data == {"type": "scan-result", "scanId": SCAN_ID, "status": status}


def test_the_apostrophe_is_the_curly_one():
    message = scan_result_message(
        scan_id=SCAN_ID, status="failed", captured_at=CAPTURED_AT
    )

    assert "’" in message.title
    assert "'" not in message.title + message.body


def test_the_printed_shop_name_stands_in_for_a_missing_english_one():
    message = scan_result_message(
        scan_id=SCAN_ID,
        status="ready",
        captured_at=CAPTURED_AT,
        en_shop_name="  ",
        jp_shop_name=" サンプルマート ",
    )

    assert message.body == "Your サンプルマート receipt is ready to split."


@pytest.mark.parametrize(
    ("captured_at", "time"),
    [
        ("2026-11-28T19:05:42.123+09:00", "19:05"),
        ("2026-11-28T07:05:00-05:00", "07:05"),
        # The phone's own offset, never the server's or UTC.
        ("2026-11-28T23:59:59+14:00", "23:59"),
        ("2026-11-28T00:00:00Z", "00:00"),
    ],
)
def test_the_time_is_the_capture_time_in_the_phones_offset(captured_at, time):
    assert capture_time(captured_at) == time
