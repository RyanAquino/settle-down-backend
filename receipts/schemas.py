"""The request and response schemas of the receipts routes.

The scan response is the public contract the mobile app is built against. It
is deliberately separate from the DTO the OCR model fills in, so rewording a
prompt-facing field description never changes the API contract.

A correction sends back what the scan returned, with the items each adjustment
applies to as a person chose them; unknown fields are ignored, so the scan's
own objects can be posted back as they are.

Background scans: the phone uploads a photo under an ID it generates, then
picks the result up from GET, or a push tells it the scan finished.
``CapturedAt`` is when the receipt's first photo was taken or chosen, kept
exactly as the phone sent it; it is parsed to word the push, and to date a
receipt that has no printed date. It is the receipt's time, not the upload's:
the app sends a retake, and a new scan ID for the same photo, with the first
photo's time, so the push, its inbox and that date agree.
``CapturedLabel`` is the capture time as the phone shows it ("12:13 AM",
"0:13"), for the push: only the phone knows whether it uses a 12- or 24-hour
clock. It is one short line of text.

``ErrorOut`` is the body of every 404, 409, 410, 413 and 503 the scan routes
answer. The app takes a 404, 409 or 410 as this backend's word only with that
body (a ``detail`` string), since whatever else answers for the URL has none,
so none of them may go out without it.

``ReceiptTaxLineOut`` is one printed tax line, and a receipt that prints a line
for each rate often prints their total too, with no rate. Beside lines with a
rate, a line without one is that total, not more tax: ``receipts.allocation``
adds up only the rated lines whenever a rate is printed, and the app shows the
tax by the same reading, so a client must not add every ``tax_amount`` up.
"""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from ninja import Schema
from pydantic import AfterValidator, Field, FiniteFloat

AdjustmentKind = Literal["discount", "points", "surcharge"]


class OCRReceiptItemOut(Schema):
    english_name: str = Field(description="The item name in English")
    japanese_name: str = Field(description="The item name as printed on the receipt")
    item_order: int = Field(
        description="The position of the item on the receipt, from 1 in printed order"
    )
    cost: float = Field(
        description=(
            "What this line cost after its share of every discount, coupon, points "
            "and surcharge, for the quantity shown; before tax when tax is added on "
            "top. 0 when the receipt did not reconcile: see list_price and "
            "reconciliation"
        )
    )
    quantity: int = Field(description="The quantity purchased on this line")
    discount: float = Field(
        description=(
            "Everything taken off this line's printed price, its own discounts and "
            "its share of receipt-wide ones, already subtracted from cost"
        )
    )
    list_price: float = Field(description="The price printed on the item's own line")


class ReceiptAllocationShareOut(Schema):
    item_order: int
    amount: float = Field(description="What this item took of the adjustment")


class ReceiptAdjustmentOut(Schema):
    printed_label: str = Field(description="The label as printed, e.g. 全品割引")
    kind: AdjustmentKind = Field(
        description="discount and points lower the amount to pay, surcharge raises it"
    )
    amount: float = Field(description="The printed amount, always positive")
    percentage: float | None = Field(description="The printed percent, if any")
    eligible_subtotal: float | None = Field(
        description="The printed base amount it was calculated on, if any"
    )
    item_orders: list[int] = Field(
        description="The items it applies to, or the items the receipt names when unresolved"
    )
    status: Literal["verified", "assumed", "unresolved"] = Field(
        description=(
            "verified: the printed numbers prove which items it covers; assumed: "
            "taken from the receipt's layout or applied to the whole receipt; "
            "unresolved: a person must choose its items"
        )
    )
    allocations: list[ReceiptAllocationShareOut] = Field(
        description="What each item took, when the receipt reconciled; otherwise empty"
    )


class ReceiptTaxLineOut(Schema):
    rate: float | None
    taxable_amount: float | None
    tax_amount: float | None


class ReconciliationOut(Schema):
    status: Literal["reconciled", "needs_review", "mismatch"] = Field(
        description=(
            "reconciled: the costs add up to the printed totals; needs_review: an "
            "adjustment's items must be chosen by a person; mismatch: the printed "
            "lines do not add up to the amount due"
        )
    )
    difference: float = Field(
        description="The unexplained difference when the status is mismatch, else 0"
    )


class OCRReceiptPostOut(Schema):
    receipt_items: list[OCRReceiptItemOut] = Field(
        description="The purchased items, in printed order"
    )
    en_shop_name: str = Field(description="The shop name in English")
    jp_shop_name: str = Field(description="The shop name as printed on the receipt")
    tax_percentage: float = Field(
        description=(
            "The printed non-zero tax rate, or the non-zero one with the largest "
            "taxable base, or 0. "
            "When the costs add up to total_amount it is for display only; "
            "otherwise it is the rate added on top of the costs"
        )
    )
    total_amount: float = Field(
        description=(
            "What the group splits: the amount paid after every discount, coupon "
            "and points. The costs add up to it, or do with tax_percentage added"
        )
    )
    receipt_date: datetime = Field(
        description=(
            "The date printed on the receipt; without one, a background scan's "
            "captured_at (when the receipt's first photo was taken or chosen), "
            "or the time of this request"
        )
    )
    receipt_image_url: str = Field(description="The url of the uploaded receipt image")
    decimal_places: int = Field(
        description="Decimal places of the receipt's currency: 0 for yen, 2 for cents"
    )
    currency: str | None = Field(
        default=None,
        pattern=r"^[A-Z]{3}$",
        description=(
            "The ISO 4217 code of the currency the receipt is printed in, such as "
            "JPY, or null when the scan could not tell. Settle Up records the "
            "group's currency and nothing is converted. Absent from results stored "
            "before it was added, which read as null"
        ),
    )
    adjustments: list[ReceiptAdjustmentOut] = Field(
        description="Every printed line that changed the amount to pay, in printed order"
    )
    tax_lines: list[ReceiptTaxLineOut] = Field(description="The printed tax lines")
    reconciliation: ReconciliationOut


class ReceiptCorrectionItemIn(Schema):
    item_order: int
    list_price: FiniteFloat


class ReceiptCorrectionAdjustmentIn(Schema):
    printed_label: str = Field(max_length=200)
    kind: AdjustmentKind
    amount: FiniteFloat
    item_orders: list[int] = Field(
        max_length=500, description="The items this adjustment applies to"
    )
    percentage: FiniteFloat | None = Field(default=None)
    eligible_subtotal: FiniteFloat | None = Field(default=None)


class ReceiptCorrectionTaxLineIn(Schema):
    rate: FiniteFloat | None = Field(default=None)
    taxable_amount: FiniteFloat | None = Field(default=None)
    tax_amount: FiniteFloat | None = Field(default=None)


class ReceiptCorrectionIn(Schema):
    decimal_places: int
    receipt_items: list[ReceiptCorrectionItemIn] = Field(max_length=500)
    adjustments: list[ReceiptCorrectionAdjustmentIn] = Field(max_length=100)
    tax_lines: list[ReceiptCorrectionTaxLineIn] = Field(
        default_factory=list, max_length=20
    )
    total_amount: FiniteFloat = Field(description="The total_amount the scan returned")


class ReceiptAllocationItemOut(Schema):
    item_order: int
    list_price: float
    cost: float
    discount: float


class ReceiptAllocationOut(Schema):
    receipt_items: list[ReceiptAllocationItemOut]
    adjustments: list[ReceiptAdjustmentOut]
    reconciliation: ReconciliationOut
    tax_percentage: float
    total_amount: float


ScanStatus = Literal[
    "queued", "processing", "ready", "needs_review", "unreadable", "failed"
]


def _require_utc_offset(value: str) -> str:
    """Accept an ISO 8601 timestamp that carries a UTC offset, unchanged.

    Python also reads an offset with seconds, which ISO 8601 does not allow: a
    receipt dated by one is stored with the offset's minutes only, so its date
    moves, and ``-23:59:59.999999`` is stored as -24:00, which cannot be read
    back.
    """
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("must be an ISO 8601 timestamp") from error
    offset = moment.utcoffset()
    if offset is None:
        raise ValueError("must carry a UTC offset, such as +09:00")
    if offset % timedelta(minutes=1):
        raise ValueError("must carry a UTC offset in whole minutes, such as +09:00")
    return value


CapturedAt = Annotated[str, Field(max_length=64), AfterValidator(_require_utc_offset)]

CapturedLabel = Annotated[str, Field(max_length=32, pattern=r"^[^\x00-\x1f\x7f]*$")]


class ScanOut(Schema):
    scan_id: UUID
    status: ScanStatus = Field(
        description=(
            "queued and processing: still going. ready: the receipt reconciled. "
            "needs_review: a person must check it (reconciliation is needs_review "
            "or mismatch). unreadable: the model could not read the photo; retake "
            "it. failed: a temporary problem outlasted the retries; upload again "
            "under a new scan ID"
        )
    )
    captured_at: str = Field(description="As the phone sent it")
    receipt: OCRReceiptPostOut | None = Field(
        description=(
            "The scan result, exactly as POST /receipt-items/ returns it, when the "
            "status is ready or needs_review; otherwise null"
        )
    )


class ErrorOut(Schema):
    detail: str


class PushTokenIn(Schema):
    expo_push_token: str = Field(
        max_length=255,
        pattern=r"^Expo(nent)?PushToken\[[^\]\s]+\]$",
        description="The installation's Expo push token, e.g. ExponentPushToken[xxxx]",
    )
