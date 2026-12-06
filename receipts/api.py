"""The receipts routes: a scan, its review step, and background scans.

The owner of background scans and push tokens is the ``X-Installation-Id``
header (``InstallationId``): the app installation today.
"""

import logging
from uuid import UUID

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from ninja import File, Router, Status, UploadedFile
from ninja.errors import HttpError
from ninja.params import FormEx, HeaderEx, P
from pydantic import ValidationError

from receipts.image_hosting import PhotoRefusedError
from receipts.scan_jobs import (
    ScanUnavailableError,
    discard_scan,
    forget_push_token,
    register_push_token,
    scan_status,
    submit_scan,
)
from receipts.scan_store import ScanConflictError, ScanDeletedError, ScanRecord
from receipts.schemas import (
    CapturedAt,
    CapturedLabel,
    ErrorOut,
    OCRReceiptPostOut,
    PushTokenIn,
    ReceiptAllocationOut,
    ReceiptCorrectionIn,
    ScanOut,
)
from receipts.services import (
    ReceiptCorrectionError,
    recalculate_receipt,
    scan_receipt,
)

logger = logging.getLogger(__name__)

router = Router(tags=["receipts"])

InstallationId = HeaderEx[
    UUID,
    P(
        alias="X-Installation-Id",
        description="The app installation that owns the scans and push token",
    ),
]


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


def _scan_out(scan_id: UUID, record: ScanRecord) -> ScanOut:
    """The scan as the phone sees it.

    A finished scan's receipt was stored by the worker that read it, possibly on
    an older response schema (results are kept for ``SCAN_RESULT_TTL``, and the
    web service and the worker deploy separately). One this version cannot
    read is answered as ``failed``, so the phone uploads the photo again under a
    new scan ID instead of polling a scan that answers 500 until it expires.
    """
    status = record.status
    receipt = None
    if record.receipt_json is not None:
        try:
            receipt = OCRReceiptPostOut.model_validate_json(record.receipt_json)
        except ValidationError:
            logger.exception(
                "Scan %s has a stored receipt this version cannot read; "
                "answering it as failed",
                scan_id,
            )
            status = "failed"
    return ScanOut(
        scan_id=scan_id,
        status=status,
        captured_at=record.captured_at,
        receipt=receipt,
    )


def _retry_later(response: HttpResponse, error: ScanUnavailableError) -> ErrorOut:
    response["Retry-After"] = str(error.retry_after)
    return ErrorOut(detail=str(error))


@router.put(
    "/scans/{scan_id}",
    response={
        200: ScanOut,
        202: ScanOut,
        409: ErrorOut,
        410: ErrorOut,
        413: ErrorOut,
        503: ErrorOut,
    },
)
def put_scan(
    request: HttpRequest,
    response: HttpResponse,
    scan_id: UUID,
    installation_id: InstallationId,
    file: File[UploadedFile],
    captured_at: FormEx[
        CapturedAt,
        P(
            description=(
                "When the receipt's first photo was taken or chosen, which a "
                "retake keeps: ISO 8601 with the phone's UTC offset, "
                "e.g. 2026-11-28T12:34:56.789+09:00"
            )
        ),
    ],
    captured_label: FormEx[
        CapturedLabel | None,
        P(
            description=(
                "The capture time as the phone shows it, e.g. 12:34 PM, for the "
                "push; without it the push uses HH:MM of captured_at"
            )
        ),
    ] = None,
) -> Status[ScanOut | ErrorOut]:
    """Upload a receipt photo to be scanned in the background.

    202: accepted; the scan finishes even if the app closes. 200: this photo
    was already uploaded under this ID, so this is its current state. 409: a
    different photo was uploaded under this ID. 410: the scan was deleted.
    413: the photo is larger than ``RECEIPT_IMAGE_MAX_BYTES``, or the photo
    host refused it (over its own size limit, or not an image it can read), so
    no upload of this photo can succeed. 503: the photo host (Retry-After: 30),
    Redis or the broker (Retry-After: 5) cannot take the upload now; send the
    same photo again after ``Retry-After`` seconds.
    """
    if file.size is None or file.size > settings.RECEIPT_IMAGE_MAX_BYTES:
        return Status(
            413,
            ErrorOut(
                detail=f"The receipt photo is larger than {settings.RECEIPT_IMAGE_MAX_BYTES} bytes."
            ),
        )
    try:
        submitted = submit_scan(
            str(installation_id),
            str(scan_id),
            photo=file.read(),
            filename=file.name or "receipt",
            captured_at=captured_at,
            captured_label=captured_label,
        )
    except ScanConflictError:
        return Status(
            409,
            ErrorOut(detail="A different photo was uploaded under this scan ID."),
        )
    except ScanDeletedError:
        return Status(410, ErrorOut(detail="This scan was deleted."))
    except PhotoRefusedError:
        return Status(413, ErrorOut(detail="The photo host refused this photo."))
    except ScanUnavailableError as error:
        return Status(503, _retry_later(response, error))
    return Status(
        202 if submitted.created else 200, _scan_out(scan_id, submitted.record)
    )


@router.get(
    "/scans/{scan_id}",
    response={200: ScanOut, 404: ErrorOut, 410: ErrorOut, 503: ErrorOut},
)
def get_scan(
    request: HttpRequest,
    response: HttpResponse,
    scan_id: UUID,
    installation_id: InstallationId,
) -> Status[ScanOut | ErrorOut]:
    """A background scan's status, and its receipt once ready or needing review.

    404: no such scan, or it expired. 410: the scan was deleted. 503: try again
    after ``Retry-After`` seconds.
    """
    try:
        record = scan_status(str(installation_id), str(scan_id))
    except KeyError:
        return Status(404, ErrorOut(detail="No scan has this ID, or it expired."))
    except ScanDeletedError:
        return Status(410, ErrorOut(detail="This scan was deleted."))
    except ScanUnavailableError as error:
        return Status(503, _retry_later(response, error))
    return Status(200, _scan_out(scan_id, record))


@router.delete("/scans/{scan_id}", response={204: None, 503: ErrorOut})
def delete_scan(
    request: HttpRequest,
    response: HttpResponse,
    scan_id: UUID,
    installation_id: InstallationId,
) -> Status[ErrorOut | None]:
    """Delete a scan and its result, and suppress its push.

    Always 204, even for an unknown scan: the ID is refused from then on. A
    worker still reading the scan discards what it finds. A scan without a
    receipt has its photo destroyed; a ready or needs_review scan keeps it,
    since that photo is the receipt's image.
    """
    try:
        discard_scan(str(installation_id), str(scan_id))
    except ScanUnavailableError as error:
        return Status(503, _retry_later(response, error))
    return Status(204, None)


@router.put("/push-token", response={204: None, 503: ErrorOut})
def put_push_token(
    request: HttpRequest,
    response: HttpResponse,
    installation_id: InstallationId,
    payload: PushTokenIn,
) -> Status[ErrorOut | None]:
    """Store the installation's Expo push token for 90 days, refreshed on every call."""
    try:
        register_push_token(str(installation_id), payload.expo_push_token)
    except ScanUnavailableError as error:
        return Status(503, _retry_later(response, error))
    return Status(204, None)


@router.delete("/push-token", response={204: None, 503: ErrorOut})
def delete_push_token(
    request: HttpRequest, response: HttpResponse, installation_id: InstallationId
) -> Status[ErrorOut | None]:
    """Forget the installation's push token."""
    try:
        forget_push_token(str(installation_id))
    except ScanUnavailableError as error:
        return Status(503, _retry_later(response, error))
    return Status(204, None)
