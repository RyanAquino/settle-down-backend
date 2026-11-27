"""What the push notification for a finished background scan says.

It names the merchant when the scan read one (the English shop name, then the
printed one), and the time the photo was taken otherwise. ``unreadable`` and
``failed`` scans have no shop name, so they always use the time. The time is
the capture time in the phone's own UTC offset, as the phone sent it.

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
    title: str
    body: str
    # Scalar strings only, so every platform delivers it unchanged.
    data: dict[str, str]


def capture_time(captured_at: str) -> str:
    """HH:MM of an ISO 8601 timestamp, in its own UTC offset."""
    return datetime.fromisoformat(captured_at).strftime("%H:%M")


def _body(status: FinishedStatus, merchant: str, at: str) -> str:
    if status == "ready":
        if merchant:
            return f"Your {merchant} receipt is ready to split."
        return f"Your receipt from {at} is ready to split."
    if status == "needs_review":
        if merchant:
            return f"Check the discounts on your {merchant} receipt before splitting."
        return f"Check the discounts on your receipt from {at} before splitting."
    if status == "unreadable":
        return f"Couldn’t read your receipt from {at}. Tap to retake the photo."
    return f"Couldn’t finish your receipt from {at}. Tap to try again."


def scan_result_message(
    *,
    scan_id: str,
    status: FinishedStatus,
    captured_at: str,
    en_shop_name: str | None = None,
    jp_shop_name: str | None = None,
) -> PushMessage:
    """The push for a finished scan; a tap opens that scan's result."""
    merchant = (en_shop_name or "").strip() or (jp_shop_name or "").strip()
    return PushMessage(
        title=_TITLES[status],
        body=_body(status, merchant, capture_time(captured_at)),
        data={"type": "scan-result", "scanId": scan_id, "status": status},
    )
