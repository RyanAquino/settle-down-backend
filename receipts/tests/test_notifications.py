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
            "Your Sample Mart receipt has discounts to confirm before splitting.",
        ),
        (
            "needs_review",
            "",
            "",
            "Check the discounts",
            "Your receipt from 19:05 has discounts to confirm before splitting.",
        ),
        (
            "unreadable",
            "Sample Mart",
            "サンプルマート",
            "Couldn’t read receipt",
            "Your receipt from 19:05 needs another photo. Tap to retake it.",
        ),
        (
            "unreadable",
            None,
            None,
            "Couldn’t read receipt",
            "Your receipt from 19:05 needs another photo. Tap to retake it.",
        ),
        (
            "failed",
            "Sample Mart",
            "サンプルマート",
            "Couldn’t finish scanning",
            "Your receipt from 19:05 is still saved. Tap to try again.",
        ),
        (
            "failed",
            None,
            None,
            "Couldn’t finish scanning",
            "Your receipt from 19:05 is still saved. Tap to try again.",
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


@pytest.mark.parametrize(
    ("status", "body"),
    [
        ("ready", "Your receipt from 12:05 AM is ready to split."),
        (
            "needs_review",
            "Your receipt from 12:05 AM has discounts to confirm before splitting.",
        ),
        (
            "unreadable",
            "Your receipt from 12:05 AM needs another photo. Tap to retake it.",
        ),
        ("failed", "Your receipt from 12:05 AM is still saved. Tap to try again."),
    ],
)
def test_the_time_is_shown_as_the_phone_shows_it(status, body):
    """Only the phone knows whether it uses a 12- or 24-hour clock."""
    message = scan_result_message(
        scan_id=SCAN_ID,
        status=status,
        captured_at="2026-11-28T00:05:42+09:00",
        captured_label=" 12:05 AM ",
    )

    assert message.body == body


@pytest.mark.parametrize("label", [None, "", "   "])
def test_without_the_phones_time_the_body_uses_hh_mm(label):
    message = scan_result_message(
        scan_id=SCAN_ID,
        status="failed",
        captured_at="2026-11-28T00:05:42+09:00",
        captured_label=label,
    )

    assert message.body == "Your receipt from 00:05 is still saved. Tap to try again."


@pytest.mark.parametrize("status", ["ready", "needs_review", "unreadable", "failed"])
def test_the_body_never_repeats_the_title(status):
    """A banner has two lines; the body says which receipt and what to do."""
    message = scan_result_message(
        scan_id=SCAN_ID, status=status, captured_at=CAPTURED_AT
    )

    assert message.title.lower() not in message.body.lower()
    assert message.body.split()[:2] != message.title.split()[:2]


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
        ("2026-11-28T23:59:59+14:00", "23:59"),
        ("2026-11-28T00:00:00Z", "00:00"),
    ],
)
def test_the_time_is_the_capture_time_in_the_phones_offset(captured_at, time):
    """The phone's own offset, never the server's or UTC."""
    assert capture_time(captured_at) == time
