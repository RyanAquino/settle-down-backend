"""The scan pipeline, recalculating corrected receipts, and their responses.

A transcription, or a person's corrections, runs through the pure allocation in
``receipts.allocation``, and these helpers map the result onto the public
schemas: ``cost`` is what each line cost after every adjustment. A receipt that
does not reconcile allocates nothing: every cost is 0 and the review step reads
``list_price``.

The synchronous route (``scan_receipt``) and the background worker
(``scan_hosted_receipt``) share the read, the allocation and the response, so
their results cannot drift; they differ only in where the photo is hosted.

``_CURRENCY_CODES`` holds the ISO 4217 currencies a receipt can be printed in:
every active code but the funds, precious metals, SDR and testing ones, plus
ANG and BGN, replaced by XCG in 2025 and the euro in 2026, which older receipts
still print. A group records one of these, so a code that is not here (YEN,
RMB, NTD) could match no group.
"""

from datetime import datetime

from asgiref.sync import sync_to_async
from django.utils import timezone

from receipts.allocation import (
    Allocation,
    PrintedReceipt,
    allocate,
    allocate_scan,
    corrected_receipt,
    from_minor_units,
)
from receipts.image_hosting import upload_receipt_image
from receipts.ocr import read_receipt
from receipts.schemas import (
    OCRReceiptItemOut,
    OCRReceiptPostOut,
    ReceiptAdjustmentOut,
    ReceiptAllocationItemOut,
    ReceiptAllocationOut,
    ReceiptAllocationShareOut,
    ReceiptCorrectionIn,
    ReceiptTaxLineOut,
    ReconciliationOut,
)
from receipts.transcription import ReceiptScan


class ReceiptCorrectionError(Exception):
    """A person's choice of items cannot be applied to the receipt."""


async def scan_receipt(photo: bytes, filename: str) -> OCRReceiptPostOut:
    """Read a receipt photo, host it, and say what each line cost.

    The photo is hosted only after a usable read, so a failed scan uploads
    nothing. The hosts' SDK and ``requests`` are blocking, so the upload runs
    in a worker thread, off the event loop; once started it cannot be
    cancelled, which is the other reason it waits for the read. A receipt with
    no printed date is dated now.

    Raises what ``read_receipt`` raises when no read was usable, and what
    ``upload_receipt_image`` raises when neither host took the photo.
    """
    scan = await read_receipt(photo)
    image_url = await sync_to_async(upload_receipt_image)(photo, filename)
    return _scanned_receipt(scan, image_url, timezone.now())


async def scan_hosted_receipt(
    photo: bytes, image_url: str, captured_at: datetime
) -> OCRReceiptPostOut:
    """Read a photo hosted at ``image_url`` and say what each line cost.

    The background worker's scan: the upload hosted the photo, and nothing is
    uploaded again. A receipt with no printed date is dated ``captured_at``,
    when its first photo was taken or chosen, which can be long before the
    worker reads it, and before this photo was taken when it is a retake.

    Raises what ``read_receipt`` raises when no read was usable.
    """
    scan = await read_receipt(photo)
    return _scanned_receipt(scan, image_url, captured_at)


def _scanned_receipt(
    scan: ReceiptScan, image_url: str, captured_at: datetime
) -> OCRReceiptPostOut:
    """Allocate a read receipt and map it onto the public scan response."""
    receipt, allocation = allocate_scan(scan)
    return _scan_response(scan, receipt, allocation, image_url, captured_at)


def recalculate_receipt(payload: ReceiptCorrectionIn) -> ReceiptAllocationOut:
    """Recalculate a scanned receipt with the items a person chose per adjustment.

    Raises ``ReceiptCorrectionError`` when a choice cannot be applied (an
    unknown item, or a discount larger than its items). Only the allocation is
    guarded, so a fault while building the response is not mistaken for one.
    """
    try:
        receipt, allocation = _corrected_allocation(payload)
    except ValueError as error:
        raise ReceiptCorrectionError(str(error)) from error
    return _allocation_response(receipt, allocation)


def item_costs(
    receipt: PrintedReceipt, allocation: Allocation
) -> list[tuple[float, float]]:
    """Each item's (cost, discount): what it cost and what discounts took off it.

    The discount is the item's share of every discount and points line, so it
    stays exact when tax or a surcharge was spread into the cost.
    """
    places = receipt.decimal_places
    reconciled = allocation.status == "reconciled"
    saved = dict.fromkeys(allocation.costs, 0)
    if reconciled:
        for entry in allocation.adjustments:
            if entry.adjustment.kind != "surcharge":
                for order, share in entry.allocations.items():
                    saved[order] += share
    return [
        (
            from_minor_units(allocation.costs[item.item_order], places),
            from_minor_units(saved[item.item_order], places),
        )
        for item in receipt.items
    ]


def adjustments_out(
    receipt: PrintedReceipt, allocation: Allocation
) -> list[ReceiptAdjustmentOut]:
    """Each printed adjustment as the response shows it.

    Its shares (``allocations``) only mean something once the whole receipt
    reconciles, so they are empty otherwise.
    """
    places = receipt.decimal_places
    reconciled = allocation.status == "reconciled"
    return [
        ReceiptAdjustmentOut(
            printed_label=entry.adjustment.label,
            kind=entry.adjustment.kind,
            amount=from_minor_units(entry.adjustment.amount, places),
            percentage=(
                None
                if entry.adjustment.percentage is None
                else float(entry.adjustment.percentage)
            ),
            eligible_subtotal=(
                None
                if entry.adjustment.eligible_subtotal is None
                else from_minor_units(entry.adjustment.eligible_subtotal, places)
            ),
            item_orders=list(entry.item_orders),
            status=entry.status,
            allocations=(
                [
                    ReceiptAllocationShareOut(
                        item_order=order, amount=from_minor_units(share, places)
                    )
                    for order, share in entry.allocations.items()
                ]
                if reconciled
                else []
            ),
        )
        for entry in allocation.adjustments
    ]


def reconciliation_out(
    receipt: PrintedReceipt, allocation: Allocation
) -> ReconciliationOut:
    return ReconciliationOut(
        status=allocation.status,
        difference=from_minor_units(allocation.difference, receipt.decimal_places),
    )


def _corrected_allocation(
    payload: ReceiptCorrectionIn,
) -> tuple[PrintedReceipt, Allocation]:
    """Allocate a scanned receipt with the items a person chose per adjustment.

    No model call and no image: the same allocation as the scan, with each
    adjustment applied to the items given. Raises ``ValueError`` when a choice
    cannot be applied (an unknown item, or a discount larger than its items).
    """
    receipt = corrected_receipt(
        decimal_places=payload.decimal_places,
        items=[(item.item_order, item.list_price) for item in payload.receipt_items],
        adjustments=[
            (
                adjustment.printed_label,
                adjustment.kind,
                adjustment.amount,
                adjustment.percentage,
                adjustment.eligible_subtotal,
            )
            for adjustment in payload.adjustments
        ],
        tax_lines=[
            (line.rate, line.taxable_amount, line.tax_amount)
            for line in payload.tax_lines
        ],
        amount_due=payload.total_amount,
    )
    allocation = allocate(
        receipt,
        scopes=[tuple(adjustment.item_orders) for adjustment in payload.adjustments],
    )
    return receipt, allocation


def _allocation_response(
    receipt: PrintedReceipt, allocation: Allocation
) -> ReceiptAllocationOut:
    """Map a corrected allocation onto the public recalculation response."""
    return ReceiptAllocationOut(
        receipt_items=[
            ReceiptAllocationItemOut(
                item_order=item.item_order,
                list_price=from_minor_units(item.price, receipt.decimal_places),
                cost=cost,
                discount=discount,
            )
            for item, (cost, discount) in zip(
                receipt.items, item_costs(receipt, allocation), strict=True
            )
        ],
        adjustments=adjustments_out(receipt, allocation),
        reconciliation=reconciliation_out(receipt, allocation),
        tax_percentage=float(allocation.tax_rate or 0),
        total_amount=from_minor_units(allocation.total, receipt.decimal_places),
    )


# fmt: off
_CURRENCY_CODES = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD",
    "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL", "BSD", "BTN", "BWP", "BYN",
    "BZD", "CAD", "CDF", "CHF", "CLP", "CNY", "COP", "CRC", "CUP", "CVE", "CZK", "DJF",
    "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS",
    "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF", "IDR", "ILS", "INR",
    "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR", "KMF", "KPW", "KRW",
    "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA",
    "MKD", "MMK", "MNT", "MOP", "MRU", "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD",
    "NGN", "NIO", "NOK", "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN",
    "PYG", "QAR", "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD",
    "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB", "TJS", "TMT",
    "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "UYU", "UZS", "VED",
    "VES", "VND", "VUV", "WST", "XAF", "XCD", "XCG", "XOF", "XPF", "YER", "ZAR", "ZMW",
    "ZWG",
})
# fmt: on


def _currency_code(read: str | None) -> str | None:
    """The currency the model read, as an ISO 4217 code, or None if it is not one."""
    code = (read or "").strip().upper()
    return code if code in _CURRENCY_CODES else None


def _scan_response(
    scan: ReceiptScan,
    receipt: PrintedReceipt,
    allocation: Allocation,
    image_url: str,
    captured_at: datetime,
) -> OCRReceiptPostOut:
    """Map an allocated scan onto the public scan response."""
    places = receipt.decimal_places
    return OCRReceiptPostOut(
        receipt_items=[
            OCRReceiptItemOut(
                english_name=printed.english_name,
                japanese_name=printed.japanese_name,
                item_order=item.item_order,
                cost=cost,
                quantity=printed.quantity,
                discount=discount,
                list_price=from_minor_units(item.price, places),
            )
            for item, printed, (cost, discount) in zip(
                receipt.items, scan.items, item_costs(receipt, allocation), strict=True
            )
        ],
        en_shop_name=scan.en_shop_name,
        jp_shop_name=scan.jp_shop_name,
        tax_percentage=float(allocation.tax_rate or 0),
        total_amount=from_minor_units(allocation.total, places),
        receipt_date=scan.receipt_date or captured_at,
        receipt_image_url=image_url,
        decimal_places=places,
        currency=_currency_code(scan.currency),
        adjustments=adjustments_out(receipt, allocation),
        tax_lines=[
            ReceiptTaxLineOut(
                rate=None if line.rate is None else float(line.rate),
                taxable_amount=(
                    None
                    if line.taxable_amount is None
                    else from_minor_units(line.taxable_amount, places)
                ),
                tax_amount=(
                    None
                    if line.tax_amount is None
                    else from_minor_units(line.tax_amount, places)
                ),
            )
            for line in receipt.tax_lines
        ],
        reconciliation=reconciliation_out(receipt, allocation),
    )
