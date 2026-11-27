from django.conf import settings
from django.http import HttpRequest
from ninja import File, Router, UploadedFile
from ninja.errors import HttpError

from receipts.schemas import (
    OCRReceiptPostOut,
    ReceiptAllocationOut,
    ReceiptCorrectionIn,
)
from receipts.services import (
    ReceiptCorrectionError,
    recalculate_receipt,
    scan_receipt,
)

router = Router(tags=["receipts"])


@router.post("/receipt-items/", response={200: OCRReceiptPostOut})
async def post_ocr_receipt(
    request: HttpRequest, file: File[UploadedFile]
) -> OCRReceiptPostOut:
    """Read a receipt photo and say what each line cost.

    ``cost`` is what each line cost after every adjustment, so the items add
    up to ``total_amount`` (or do with ``tax_percentage`` added on top). A scan
    that does not reconcile allocates nothing: every cost is 0 and the review
    step reads ``list_price``. A photo larger than ``RECEIPT_IMAGE_MAX_BYTES``
    is refused with 413 before it is read, sent to the model or hosted.
    """
    if file.size is None or file.size > settings.RECEIPT_IMAGE_MAX_BYTES:
        raise HttpError(
            413,
            f"The receipt photo is larger than {settings.RECEIPT_IMAGE_MAX_BYTES} bytes.",
        )
    return await scan_receipt(file.read(), file.name or "receipt")


@router.post("/allocations/", response={200: ReceiptAllocationOut})
def post_receipt_allocation(
    request: HttpRequest, payload: ReceiptCorrectionIn
) -> ReceiptAllocationOut:
    """Recalculate a scanned receipt with the items a person chose per adjustment.

    No model call and no image: the same allocation as the scan, with each
    adjustment applied to the items given. A choice that cannot be applied
    (an unknown item, or a discount larger than its items) is a 422.
    """
    try:
        return recalculate_receipt(payload)
    except ReceiptCorrectionError as error:
        raise HttpError(422, str(error)) from error
