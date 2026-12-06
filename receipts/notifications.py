"""What the push notification for a finished background scan says.

It names the merchant when the scan read one (the English shop name, then the
printed one), and the time the receipt was first photographed otherwise.
``unreadable`` and ``failed`` scans have no shop name, so they always use the
time. The time is the capture time as the phone shows it, which it sends with
the photo, because only the phone knows whether it uses a 12- or 24-hour clock;
for a phone that sent none it is HH:MM in the phone's own UTC offset. A retake
is sent with the first photo's time, which is the time the app's inbox lists
the receipt under, so the push points at an entry there. The body never repeats
the title: it says which receipt, and what to do.

Pure: no Django, HTTP or SDK imports (enforced by import-linter).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

FinishedStatus = Literal["ready", "needs_review", "unreadable", "failed"]

_TITLES: dict[FinishedStatus, str] = {
    "ready": "Receipt ready",
    "needs_review": "Check the discounts",
    "unreadable": "Couldn’t read receipt",
    "failed": "Couldn’t finish scanning",
}


@dataclass(frozen=True)
class PushMessage:
    """A push's title, body and data.

    ``data`` holds scalar strings only, so every platform delivers it unchanged.
    """

    title: str
    body: str
    data: dict[str, str]


def capture_time(captured_at: str) -> str:
    """HH:MM of an ISO 8601 timestamp, in its own UTC offset."""
    return datetime.fromisoformat(captured_at).strftime("%H:%M")


def _body(status: FinishedStatus, merchant: str, at: str) -> str:
    receipt = f"Your {merchant} receipt" if merchant else f"Your receipt from {at}"
    if status == "ready":
        return f"{receipt} is ready to split."
    if status == "needs_review":
        return f"{receipt} has discounts to confirm before splitting."
    if status == "unreadable":
        return f"Your receipt from {at} needs another photo. Tap to retake it."
    return f"Your receipt from {at} is still saved. Tap to try again."


def scan_result_message(
    *,
    scan_id: str,
    status: FinishedStatus,
    captured_at: str,
    captured_label: str | None = None,
    en_shop_name: str | None = None,
    jp_shop_name: str | None = None,
) -> PushMessage:
    """The push for a finished scan; a tap opens that scan's result."""
    merchant = (en_shop_name or "").strip() or (jp_shop_name or "").strip()
    at = (captured_label or "").strip() or capture_time(captured_at)
    return PushMessage(
        title=_TITLES[status],
        body=_body(status, merchant, at),
        data={"type": "scan-result", "scanId": scan_id, "status": status},
    )
