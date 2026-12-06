"""Celery tasks for background scans: read the photo, send the push, destroy it.

The scan state in Redis (``receipts.scan_store``) is the source of truth, and a
message only a hint to look at it. ``process_scan`` claims the scan, downloads
the photo the upload hosted, reads and allocates it with the synchronous
route's code, and commits the outcome only while its claim holds;
``notify_scan`` then sends the push in a task of its own, so a push retry never
reads the photo again.

Outcomes:

- ``ready`` or ``needs_review``: the pipeline returned a receipt, which
  reconciled or needs a person to review it. The hosted photo is its image.
- ``unreadable``: the model run ended without a usable transcription.
- ``failed``: a temporary problem (model provider, network, the photo host,
  the soft time limit) outlasted the retries, the photo is gone from its host,
  or something unexpected went wrong.

A ``failed`` scan is logged with its scan ID, claim count and traceback
(``_ENDINGS``), an ``unreadable`` one as a warning without one.

A scan that ends ``unreadable`` or ``failed`` has its photo destroyed by
``destroy_photo``, since no receipt will show it.

A message that finds its scan already finished queues the push again, and for
a scan without a receipt the destroy: the run that finished it may have ended
right after its commit, before it queued them. A push is claimed before it is
sent and recorded once it is, and Cloudinary answers "not found" for a photo
already destroyed, so the repeats are harmless.

A push is claimed for one run at a time, until a deadline, as a scan is. A
message that finds the push held (a copy the broker put back while the first
delivery still sends, or a claim nobody ended: its run died, or lost the reply
to its claim, or could not give it back) looks again at that deadline, then
sends the push unless it was sent meanwhile. Such a push is late, and can
arrive twice when the run that died had sent it, which the app handles; it is
lost only when the message that waits for it has no retry left.

A scan gets at most ``MAX_CLAIMS`` claims, counting the ones a dying worker
lost, so a photo that keeps killing the worker cannot loop forever. After a
temporary failure the next claim comes ``RETRY_COUNTDOWNS`` seconds later: two
retries. A message whose own earlier delivery holds the scan (a copy the
broker put back after the visibility timeout, or a redelivery after its worker
child died or its worker lost the broker connection) waits for that claim's
deadline before it looks again. A whole worker that is killed puts nothing
back: its messages, a push it was sending among them, come back only after
the visibility timeout, by when every claim it held has ended.

Celery acknowledges a task that raised, so a scan store call that fails
because Redis cannot serve it for now (``_STORE_UNAVAILABLE``: a dropped
connection, a timeout, a Redis that refuses writes, as after a snapshot it
could not save or on a replica a failover left at the address, or a key other
clients kept changing between the call's read and its write) must not end
the task: that would leave the scan stuck until the phone asks about it, with
no push. The message is retried instead, ``REDIS_RETRY_COUNTDOWN`` seconds
later, and the next run finds in the scan store what is left to do. A run the
soft time limit strikes just after the read is retried the same way
(``_INTERRUPTED`` is what ends a run early outside the read itself). A commit
and the calls that claim, give back and record a push are first tried again
within the run, ``STORE_RETRY_PAUSES`` seconds apart (``_insist``), so the
outcome is not lost and the push is not late. Any other ``ResponseError`` is a
bug, and ends the task.

Where the broker is the same Redis server (the default), a Redis that refuses
writes refuses the broker's too: the retry cannot be published and the message
cannot be acknowledged, so it stays unacknowledged and comes back after the
visibility timeout, and the worker itself stops on its refused ``BRPOP``. The
retry is what keeps the message where the broker still takes writes.
"""

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any, Literal

import redis
from celery import Task, shared_task
from celery.exceptions import OperationalError, SoftTimeLimitExceeded
from cloudinary.exceptions import Error as CloudinaryError
from pydantic_ai import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior

from receipts import scan_store
from receipts.allocation import TranscriptionError
from receipts.expo_push import PushTemporaryError, send_push
from receipts.image_hosting import cloudinary_destroy_file, download_receipt_image
from receipts.notifications import scan_result_message
from receipts.scan_store import (
    AlreadyFinished,
    ContendedError,
    Held,
    PushHeld,
    WritesRefusedError,
)
from receipts.services import scan_hosted_receipt

logger = logging.getLogger(__name__)

MAX_CLAIMS = 3
RETRY_COUNTDOWNS = (15, 60)
PUSH_RETRY_COUNTDOWNS = (30, 120, 300)
"""Seconds before each push retry, below the visibility timeout.

No more of them than Celery's default ``max_retries`` (3), which would cut the
last ones short.
"""
DESTROY_RETRY_COUNTDOWNS = (30, 120, 300)
"""Seconds before each retry of a photo's destruction, below the visibility timeout.

No more of them than Celery's default ``max_retries`` (3), which would cut the
last ones short.
"""
REDIS_RETRY_COUNTDOWN = 30
STORE_RETRY_PAUSES = (0.5, 2.0)
_STORE_UNAVAILABLE = (
    redis.ConnectionError,
    redis.TimeoutError,
    WritesRefusedError,
    ContendedError,
)
_INTERRUPTED = (*_STORE_UNAVAILABLE, SoftTimeLimitExceeded)

Outcome = Literal["temporary", "unreadable", "failed"]

_ENDINGS: dict[Outcome, str] = {
    "temporary": "Scan %s failed: a temporary problem outlasted claim %d",
    "failed": "Scan %s failed (claim %d)",
}


class _WorkerLoop:
    """One long-lived event loop per worker process.

    The OCR agent is built once per process and keeps an HTTP client bound to
    the loop it first ran on, so every scan in a process runs on the same
    loop. A forked child starts its own: the loop is tied to the process ID.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pid: int | None = None

    def get(self) -> asyncio.AbstractEventLoop:
        if self._loop is None or self._pid != os.getpid() or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            self._pid = os.getpid()
        return self._loop

    def run[T](self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run a coroutine to completion on this process's loop.

        If the loop itself is interrupted (the soft time limit raises from a
        signal handler while the loop waits), the coroutine is cancelled before
        the error propagates, so it never resumes during the next scan.
        """
        loop = self.get()
        task = loop.create_task(coroutine)
        try:
            return loop.run_until_complete(task)
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    loop.run_until_complete(task)
            raise


worker_loop = _WorkerLoop()


def classify(error: Exception) -> Outcome:
    """Whether a failed scan may work when tried again, or how it ended.

    A ``ModelAPIError`` is a provider that could not be reached or timed out.
    An ``OSError`` is a socket timeout, or a photo download that failed with a
    connection error, a timeout, a 408, a 429 or a 5xx, which ``requests`` all
    raises as ``OSError``. A photo its host no longer has (``PhotoGoneError``,
    any other 4xx) will not come back, so it fails the scan like anything
    unexpected.
    """
    if isinstance(error, ModelHTTPError):
        transient = error.status_code in {408, 429} or error.status_code >= 500
        return "temporary" if transient else "failed"
    if isinstance(error, ModelAPIError | SoftTimeLimitExceeded | OSError):
        return "temporary"
    if isinstance(error, UnexpectedModelBehavior | TranscriptionError):
        return "unreadable"
    return "failed"


@shared_task(bind=True, name="receipts.process_scan", max_retries=None)
def process_scan(self: Task[[str, str], None], owner: str, scan_id: str) -> None:
    """Read one accepted scan's photo and record what came of it."""
    try:
        _process_scan(self, owner, scan_id)
    except _INTERRUPTED as error:
        logger.warning(
            "Scan %s was interrupted outside the read; trying again in %d s",
            scan_id,
            REDIS_RETRY_COUNTDOWN,
            exc_info=True,
        )
        raise self.retry(countdown=REDIS_RETRY_COUNTDOWN, exc=error) from error


def _process_scan(task: Task[[str, str], None], owner: str, scan_id: str) -> None:
    """Claim the scan, read its photo and finish it, unless the claim says otherwise.

    A redelivered message keeps its task ID, so it finds a scan its own earlier
    delivery holds; a run without one never matches another. A message that
    finds the scan ``Held`` is a copy the visibility timeout put back while the
    first delivery still waited or ran, or a redelivery after it died: it looks
    again once the claim has ended, never while it may still commit.

    An unreadable scan (a blurred photo, or not a receipt: the phone asks for
    another one) is an outcome, not a fault, so it is logged as one line with
    the reason (its repr, without the model's whole response) and no traceback.
    """
    fence = secrets.token_hex(16)
    task_id = task.request.id or secrets.token_hex(16)
    claim = scan_store.claim(owner, scan_id, task_id=task_id, fence=fence)
    if isinstance(claim, Held):
        countdown = claim.seconds_left + 1
        logger.info(
            "Scan %s is held by an earlier delivery of this message; "
            "looking again in %d s",
            scan_id,
            countdown,
        )
        raise task.retry(countdown=countdown)
    if isinstance(claim, AlreadyFinished):
        logger.info(
            "Scan %s already ended %s; queuing its push and destroy again",
            scan_id,
            claim.status,
        )
        _queue_ending(owner, scan_id, claim.status, claim.photo_id)
        return
    if claim is None:
        logger.info("Scan %s is not waiting to be read; nothing to do", scan_id)
        return
    if claim.attempts > MAX_CLAIMS:
        logger.error(
            "Scan %s was claimed %d times without finishing; giving up",
            scan_id,
            claim.attempts,
        )
        _finish(owner, scan_id, fence, "failed", None, photo_id=claim.photo_id)
        return

    try:
        photo = download_receipt_image(claim.photo_url)
        receipt = worker_loop.run(
            scan_hosted_receipt(
                photo, claim.photo_url, datetime.fromisoformat(claim.captured_at)
            )
        )
    except Exception as error:
        outcome = classify(error)
        if outcome == "temporary" and claim.attempts < MAX_CLAIMS:
            logger.warning(
                "Scan %s hit a temporary failure (claim %d); trying again",
                scan_id,
                claim.attempts,
                exc_info=True,
            )
            if scan_store.release(owner, scan_id, fence=fence):
                raise task.retry(
                    countdown=RETRY_COUNTDOWNS[claim.attempts - 1], exc=error
                ) from error
            return
        if outcome == "unreadable":
            logger.warning(
                "Scan %s is unreadable (claim %d): %r", scan_id, claim.attempts, error
            )
        else:
            logger.exception(_ENDINGS[outcome], scan_id, claim.attempts)
        _finish(
            owner,
            scan_id,
            fence,
            "unreadable" if outcome == "unreadable" else "failed",
            None,
            photo_id=claim.photo_id,
        )
        return

    status: scan_store.FinishedStatus = (
        "ready" if receipt.reconciliation.status == "reconciled" else "needs_review"
    )
    _finish(
        owner,
        scan_id,
        fence,
        status,
        receipt.model_dump_json(),
        photo_id=claim.photo_id,
    )


def _finish(
    owner: str,
    scan_id: str,
    fence: str,
    status: scan_store.FinishedStatus,
    receipt_json: str | None,
    *,
    photo_id: str | None,
) -> None:
    """Commit the outcome, then queue its push, unless the claim was lost.

    A scan that ended without a receipt also has its photo destroyed, unless
    the claim gave no ``photo_id`` (an earlier Redis process stored the scan).
    A lost claim leaves the photo alone: the scan was deleted, and its delete
    destroys the photo, or another claim still has to read it.

    When every try of the commit fails, the error ends the run and the message
    is retried: the retry reads the scan again if no try applied, and queues
    the push and destroy if one did.
    """
    committed = _insist(
        lambda: scan_store.commit(
            owner, scan_id, fence=fence, status=status, receipt_json=receipt_json
        ),
        "commit",
        scan_id,
    )
    if not committed:
        logger.info(
            "Scan %s was deleted or claimed again; dropping its %s outcome",
            scan_id,
            status,
        )
        return
    _queue_ending(owner, scan_id, status, photo_id)


def _queue_ending(
    owner: str,
    scan_id: str,
    status: scan_store.FinishedStatus,
    photo_id: str | None,
) -> None:
    """Queue what a finished scan needs: its push, and for one without a
    receipt the destroy of its photo, when the claim named it."""
    try:
        notify_scan.delay(owner, scan_id)
    except OperationalError:
        logger.exception("Could not queue the push for scan %s", scan_id)
    if status in {"unreadable", "failed"} and photo_id is not None:
        destroy_later(photo_id)


def _insist[T](call: Callable[[], T], doing: str, scan_id: str) -> T:
    """A scan store call, tried again within the run when Redis cannot serve it.

    Only for calls the scan store answers the same when they are repeated: it
    acknowledges the same fence committing or claiming again, so a try whose
    reply was lost still learns what it did. When every try fails, the last
    error is raised.
    """
    for pause in STORE_RETRY_PAUSES:
        try:
            return call()
        except _STORE_UNAVAILABLE:
            logger.warning(
                "Could not %s scan %s; trying again in %.1f s",
                doing,
                scan_id,
                pause,
                exc_info=True,
            )
            time.sleep(pause)
    return call()


@shared_task(bind=True, name="receipts.notify_scan")
def notify_scan(self: Task[[str, str], None], owner: str, scan_id: str) -> None:
    """Tell the owner's phone that a scan finished, if it still wants to know.

    A scan the phone picked up and deleted gets no push. One it picked up
    whose delete has not arrived yet still gets one, which the app hides while
    that receipt is on screen. A push Expo could not take yet, or a scan store
    call that failed, is retried. A push another run holds is looked at again
    when that claim ends, which counts as one of the retries.
    """
    try:
        held = _send_scan_push(owner, scan_id)
    except (PushTemporaryError, *_STORE_UNAVAILABLE) as error:
        if self.request.retries < len(PUSH_RETRY_COUNTDOWNS):
            logger.warning(
                "The push for scan %s could not be sent yet; trying again",
                scan_id,
                exc_info=True,
            )
            raise self.retry(
                countdown=PUSH_RETRY_COUNTDOWNS[self.request.retries], exc=error
            ) from error
        logger.exception("Gave up sending the push for scan %s", scan_id)
        return
    if held is None:
        return
    if self.request.retries < len(PUSH_RETRY_COUNTDOWNS):
        countdown = held.seconds_left + 1
        logger.info(
            "The push for scan %s is held by another run; looking again in %d s",
            scan_id,
            countdown,
        )
        raise self.retry(countdown=countdown)
    logger.error(
        "Gave up on the push for scan %s, which another run still holds", scan_id
    )


def _send_scan_push(owner: str, scan_id: str) -> PushHeld | None:
    """Send the scan's push, unless it was sent or another run holds it.

    The push is claimed first, under a fence of this run's own, so a copy of
    the message never sends while this run may: it is answered ``PushHeld``,
    which is returned for the message to look again when the claim ends. A
    push Expo cannot take yet is given back, for the retry to claim at once. A
    push Expo answered for good (sent, or refused) is recorded, and no later
    message sends it again.

    A push that was sent but could not be recorded is left at that: failing
    the run would have its retry send it again for certain, where now only
    another message for the scan, after the claim has ended, would.
    """
    token = scan_store.push_token(owner)
    if token is None:
        return None
    fence = secrets.token_hex(16)
    record = _insist(
        lambda: scan_store.claim_push(owner, scan_id, fence=fence),
        "claim the push of",
        scan_id,
    )
    if record is None or isinstance(record, PushHeld):
        return record
    shop: dict[str, Any] = {}
    if record.receipt_json is not None:
        shop = json.loads(record.receipt_json)
    message = scan_result_message(
        scan_id=scan_id,
        status=record.status,
        captured_at=record.captured_at,
        captured_label=record.captured_label,
        en_shop_name=shop.get("en_shop_name"),
        jp_shop_name=shop.get("jp_shop_name"),
    )
    try:
        delivery = send_push(token, message)
    except PushTemporaryError:
        _insist(
            lambda: scan_store.release_push(owner, scan_id, fence=fence),
            "give back the push of",
            scan_id,
        )
        raise
    try:
        _insist(
            lambda: scan_store.commit_push(owner, scan_id),
            "record the push of",
            scan_id,
        )
    except _STORE_UNAVAILABLE:
        logger.warning(
            "The push for scan %s was sent but could not be recorded; "
            "another message for the scan may send it again",
            scan_id,
            exc_info=True,
        )
    if delivery == "device_not_registered":
        logger.info("The push token for scan %s is no longer valid", scan_id)
        scan_store.forget_push_token(owner, token)
    return None


@shared_task(bind=True, name="receipts.destroy_photo")
def destroy_photo(self: Task[[str], None], public_id: str) -> None:
    """Destroy a hosted photo that never became a receipt.

    Any Cloudinary error is retried a few times, then logged and given up,
    which leaves the photo hosted. The SDK raises its base ``Error`` for a
    network failure as well as for an answer it cannot read, so its errors do
    not tell a passing failure from a lasting one, and a destroy is cheap to
    repeat.
    """
    try:
        cloudinary_destroy_file(public_id)
    except CloudinaryError as error:
        if self.request.retries < len(DESTROY_RETRY_COUNTDOWNS):
            logger.warning(
                "Could not destroy photo %s yet; trying again",
                public_id,
                exc_info=True,
            )
            raise self.retry(
                countdown=DESTROY_RETRY_COUNTDOWNS[self.request.retries], exc=error
            ) from error
        logger.exception("Gave up destroying photo %s", public_id)


def destroy_later(public_id: str) -> None:
    """Queue a hosted photo's destruction; a publish that fails is only logged.

    The request or the scan that wants the photo gone never fails for it: the
    photo then stays hosted.
    """
    try:
        destroy_photo.delay(public_id)
    except OperationalError:
        logger.exception("Could not queue the destruction of photo %s", public_id)
