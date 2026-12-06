# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`README.md` is the human-facing reference: full setup, the env-var table, the API reference with example payloads, the CI overview, and the architecture diagram.
**This file is the agent's operating guide:** the non-obvious, gotcha-level context to read before changing anything financial, infra, or test-related.
Don't duplicate the README; consult it for the full picture.

## What this is

A Django + Django-Ninja REST API that turns a photo receipt into a settled [Settle Up](https://settleup.io) group expense.
It is a **stateless middleman**, not a typical Django app: each app's `models.py` is empty and there is no `admin.py`.
There is no app-owned data in a database; state lives in Firebase (via Settle Up), Redis (cache, background scans, Celery broker), Cloudinary (images), or the client.
A Celery worker, run from the same image, reads the photos of background scans.
The SQLite DB exists only for Django's built-in apps and is untouched by the tests.

## Conventions

- Python code has no `#` comments, only docstrings; tool directives such as `# noqa`, `# type: ignore` and `# pragma: no cover` stay.
  Reasoning a comment would have carried goes into the nearest module, class or function docstring.
  A ninja `Schema`'s class docstring becomes its OpenAPI description, so reasoning about a schema goes in its module docstring.
- Code never passes a setting, flag or argument that only restates the library's default.

## Commands

Everything runs through **uv** on Python 3.14, pinned in `.python-version` (uv installs it if missing).
Python 3.15 needs Django 6.1, so the project stays on 3.14 while it is on the Django 5.2 LTS line.
`uv run` re-locks and syncs automatically when `pyproject.toml` changes.

```bash
uv sync                                   # install ALL deps incl. the dev group (uv includes dev by default)
uv sync --no-dev                          # runtime deps only (prod parity)

uv run python manage.py runserver         # local dev server (async views work under runserver)
uv run hypercorn settledown.asgi:application --bind 0.0.0.0:8000   # how prod/Docker runs it
uv run celery -A settledown worker --concurrency 2 --loglevel INFO   # the background scan worker

uv run pytest                             # tests (no Redis/network needed; all boundaries mocked; `live` deselected)
uv run pytest --cov                       # with the 100% line+branch coverage gate CI enforces
uv run pytest settle_up/tests/test_transaction.py::TestTransaction::test_fractional_tax_balances_to_total
uv run pytest -m live                     # opt-in: real OpenRouter call (needs a valid key + receipt image)
uv run pytest -m redis                    # the scan store on a real Redis at REDIS_TEST_URL (default 127.0.0.1:6380/15)
REQUIRE_REDIS=1 uv run pytest --cov       # as CI: a missing Redis fails the redis tests instead of skipping them

uv run black .                            # format (CI: --check)
uv run ruff check .                       # lint, incl. bandit (S), Django (DJ), async (ASYNC) rules
uv run mypy .                             # types (django-stubs + pydantic plugins)
uv run lint-imports                       # architecture contracts
uv run deptry .                           # declared deps == imported deps

UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest settledown/tests/test_openapi_schema.py   # after an intentional API change
```

`uv run python manage.py migrate` is **optional**: there are no app models or migrations, only Django's built-ins.
The running app **does** require Redis (`django_redis` cache backend) and the env vars documented in `README.md`; the tests do not, except the ones marked `redis`.
Background scans also need the worker, Redis 6.2.5 or later (6.0.15 or later on the 6.0 line, for the reason under Background scans; `docker compose up redis` runs one) and working Cloudinary credentials.
For the `redis` tests, start a throwaway one, which must be a server of their own (see Testing): `docker run -d --rm --name settledown-test-redis -p 127.0.0.1:6380:6379 redis:8`.

## Architecture

Request entry is `settledown/api.py`: one `NinjaAPI` protected by `GlobalAuth`, an `HttpBearer` that compares the token to `settings.APP_AUTH` in constant time and rejects everything when `APP_AUTH` is unset.
The layout follows the Django Ninja docs: the project package `settledown/` only wires the apps together, importing each app's router and mounting it (`api.add_router("/v1/receipts/", receipts_router)`).
Each app (`receipts/`, `settle_up/`) keeps its routes on a tagged `Router` in `api.py`, its schemas in `schemas.py`, and its services in `services.py`.
Routes call the functions below them directly, map their errors to HTTP and build their response; the money math and the upstream calls never live in a route, and the two apps never import each other or the project package.

- `/api/v1/receipts/receipt-items/` (`receipts/api.py`) is **the OCR flow**: the route refuses a photo over `RECEIPT_IMAGE_MAX_BYTES` with a 413 before touching it, then calls `services.scan_receipt()`: it reads the photo with `ocr.read_receipt()`, hosts it with `image_hosting.upload_receipt_image()`, allocates it with `allocation.allocate_scan()` and maps the result onto `OCRReceiptPostOut` with the response helpers in `services.py` (`item_costs`, `adjustments_out`, `reconciliation_out`), which the allocations route shares.
  Background scans run the same read, allocation and response through `services.scan_hosted_receipt()`, with the photo the upload already hosted, so their results cannot drift.
  `ocr.read_receipt()` runs an async `pydantic-ai` `Agent` from `get_openrouter_receipt_agent()` (OpenRouter, model `settings.OPENROUTER_MODEL`), which reads the uploaded image with a strict `ToolOutput(ReceiptScan)` (`receipts/transcription.py`).
  The image's media type comes from its bytes (`ocr.image_media_type`), because uploads are phone photos whose declared type is often generic.
  The model only **transcribes**: printed item prices, every printed line that changes the amount to pay (discounts, coupons, points, surcharges, each with its printed amount, percent, base and the items it names), the tax lines and the amount due.
  It never nets a discount into a price or computes a total.
  `receipts/allocation.py` does all of that money math (see below), and the response's `cost` is each line's share after every adjustment.
  It has one tool, `translate_jp_to_en_text` (Google Translate); a failed translation is logged and answered with `TRANSLATION_UNAVAILABLE`, never `ModelRetry`, so a blocked translator cannot spend the run's retries and fail the scan.
  The output validator (`validate_receipt_scan`) asks for a re-read only when a transcription cannot be read as money, and for at most one targeted re-read when it does not add up; it records every attempt in `ScanAttempts` (the run's deps) and the run ends with the best one, not the last.
  If a later read fails outright, `read_receipt()` still answers with the best earlier attempt.
  `get_receipt_agent()` is an alternate OpenAI/LLM7 factory (`gpt-5-mini`) wrapped by `receipts/llm7.py` (`LLM7ChatModel`), a parsing workaround; don't delete it as dead code.
  The image is then hosted by `image_hosting.upload_receipt_image(data, filename)` on Cloudinary, falling back to catbox.moe on any exception (logged with its traceback); a catbox failure propagates.
  The SDK and `requests` are blocking, so the pipeline awaits `sync_to_async(upload_receipt_image)`: Django's ASGI handler gives each request its own worker thread, and the upload runs there, off the event loop.
  It stays after the read on purpose: a failed scan uploads nothing, and an upload already running in a thread cannot be cancelled (catbox uploads are public and cannot be deleted).
- `/api/v1/receipts/allocations/` recalculates a scanned receipt with the items a person chose for each adjustment (the app's review step), through `services.recalculate_receipt()`; no model call.
  A choice that cannot be applied raises `ReceiptCorrectionError`, which the route turns into a 422.
  Only the allocation is guarded, so a fault while building the response (a pydantic `ValidationError` is a `ValueError`) stays a 500.
- `/api/v1/receipts/scans/{scan_id}` and `/api/v1/receipts/push-token` are **background scans** (see below); every one of them requires an `X-Installation-Id` UUID header, the owner, besides the bearer token.
- `/api/v1/settle-up/...` (`settle_up/api.py`) lists groups, lists members, and creates a transaction.
  All delegate to `SettleUpClient` (`settle_up/services.py`).
  The app deletes its draft on any 2xx from the transaction route, so a write Settle Up refuses (a 4xx, `SettleUpWriteError.refused`) is a 424 and one it fails (a 5xx) is a 502, never a 204; a body with nothing to split (`NothingToSplitError`) is a 422.

Swagger UI is at `/api/docs` (no trailing slash; authorize with the `APP_AUTH` bearer token).

### Background scans (`receipts/scan_store.py`, `scan_decisions.py`, `scan_jobs.py`, `tasks.py`)

The phone uploads a photo under a scan ID it generates (`PUT /scans/{scan_id}`), a Celery worker reads it, and the phone picks the result up with `GET` (or a push tells it to), then `DELETE`s it.
The contract the app is built against is `openapi.json` plus the README's API reference (status codes, `Retry-After`, the push payload and copy, and what the app relies on).

- **The Redis state is the source of truth; a Celery message is only a hint.**
  Every state change is atomic, with Redis's own `TIME`, on a key that names the owner (`scan:{owner}:{scan_id}`), so another owner's scan is never found.
  Each scan store call that may write is one optimistic transaction (`scan_store._transact`): it watches the key, reads it, decides in a pure function of `scan_decisions.py`, and sends its writes in one `MULTI`/`EXEC`, which Redis applies only if the key did not change or expire since the watch; when it did, the call reads and decides again, at most `TRANSACTION_TRIES` times, and then raises `scan_store.ContendedError`.
  `lookup` writes nothing, so it reads the scan and the clock together in one `MULTI`/`EXEC`, with no `WATCH`.
  The transactions cost round trips: a call sends `WATCH`, `HGETALL` and `TIME` (and `INFO server` for `accept`, `claim` and `delete`), then its writes or an `UNWATCH`, four or five round trips where the Lua scripts they replaced took one; measured on a local Redis 8, a claim took about 1.2 ms on average against the script's 0.3 ms.
  A call whose decision raises (an upload's 409 or 410, a hash with an unknown status) sends neither, and redis-py still counts one whose write Redis refused as watching: either way `_Transaction` closes the connection, and the next call on the pool connects again first (a TCP connect and redis-py's handshake).
- **The photo lives on Cloudinary; Redis keeps only its reference** (`photo_url`, `photo_id` in the scan hash).
  There is no pending-bytes cap: a scan is a few small fields.
- **Recognise, then host, then accept, then publish, then confirm**, in `scan_jobs.submit_scan`: `recognise` answers a known ID (a replay, a 409, a 410) before anything is hosted, and reserves a new one (a status-less hash with `reserved_ms`, for `scan_store.RESERVATION_SECONDS`, which every call reads as unknown); only a new ID's photo is hosted, with `image_hosting.cloudinary_upload_file` (no catbox fallback: catbox uploads are public and cannot be destroyed); `accept` stores the `queued` scan with the reference, the publish queues `process_scan`, and `confirm` records the enqueue (`enqueued_ms`).
  A replay that needs no message is answered with what `recognise` read.
  The reservation is a write on purpose: a Redis that serves reads but refuses writes (a failed snapshot with `stop-writes-on-bgsave-error`, a replica after a failover) fails the upload before its photo is hosted, where a read-only `recognise` let every retry host and leak another photo.
  A Cloudinary failure that may pass is `ScanUnavailableError` with `Retry-After: 30` (every retry sends the whole photo again); Redis or the broker down, or a scan other requests kept changing through every try of a transaction (`scan_store.ContendedError`), is one with `Retry-After: 5`; the phone retries with the same bytes, which is a replay (200), never a second scan.
  The app sends the photo again as soon as that `Retry-After` is over, so the two values (`scan_jobs.RETRY_AFTER_HOSTING`, `RETRY_AFTER_UNAVAILABLE`) are how often it tries.
  A photo Cloudinary refuses (a 400, `cloudinary.exceptions.BadRequest`: over the plan's size limit, or not an image it reads) is `image_hosting.PhotoRefusedError`, which `put_scan` answers with the 413 the app treats as final: it keeps the photo as `rejected`, never sends it again and asks for another one, from the camera or the library.
  A 503 there would have the app send the same bytes again after every `Retry-After`, for good.
  `RECEIPT_IMAGE_MAX_BYTES` (20 MiB) is independent of the Cloudinary plan's limit, so a photo between the two is received and sent to Cloudinary in full before that 413 (README, Environment variables).
  **An upload now waits for Cloudinary**, and a Cloudinary outage makes every new upload a 503.
  Each Cloudinary call passes `urllib3.Timeout(connect=CLOUDINARY_CONNECT_TIMEOUT, read=UPSTREAM_HTTP_TIMEOUT)` (`image_hosting._cloudinary_timeout`), which the SDK hands to urllib3 as is.
  The SDK keeps urllib3's default retries, which try a connection four times even for a POST, so an unreachable Cloudinary fails in about 20 s; a plain 30 s timeout held such an upload for 2 minutes, and the phone never saw the 503 or its `Retry-After`.
  **The app's upload limit is sized from these values**: the time to send the photo at about 0.5 Mbps, plus 60 s for the answer (`uploadAnswerTime` in the app's `utils/scan-api.ts`).
  Those 60 s are four connection tries of `CLOUDINARY_CONNECT_TIMEOUT`, one read of `UPSTREAM_HTTP_TIMEOUT`, 5 s for a Redis or broker call that times out and 5 s for the answer to travel, so the defaults use all of them.
  A scan store call sends several commands, each with the cache's 5 s socket timeout, and a Redis that stops answering still fails it in one timeout: `_transact` never waits on a connection that failed (see Gotchas), and `lookup` makes one round trip; `test_a_redis_that_stalls_fails_the_call_in_one_socket_timeout` and `test_a_redis_that_stalls_fails_a_lookup_in_one_socket_timeout` measure it.
  A Redis that answers, but slowly, costs a new scan's upload thirteen round trips (`recognise`, `accept`, `confirm`) where the Lua scripts took three.
  Raise the app's value before raising either timeout, the SDK's retries or the cache's or the broker's socket timeouts: a phone that gives up first never sees the 503, and sends the whole photo again seconds later.
  The request blocks on the Cloudinary SDK, which is fine: the scan routes are sync views, so Django runs each request in a worker thread of its own, off the event loop.
- **The worker downloads the photo** (`image_hosting.download_receipt_image`, in the task body, inside the read's `try`) and passes the stored URL on as `receipt_image_url`; nothing is uploaded again.
  A connection error, a timeout, a 408, a 429 (`image_hosting.PASSING_CLIENT_ERRORS`) or a 5xx is an `OSError` (`requests`), so `tasks.classify` makes it temporary; any other 4xx is `PhotoGoneError`, and the scan ends `failed`.
- **Redis runs with its default configuration**, so a crash loses what changed since its last snapshot (a graceful restart with a volume keeps everything).
  A lost scan's `GET` is a 404, and the app, which keeps the photo until it has the result, uploads it again under a new scan ID at its next status check, with no push for the lost one.
  A scan can be read again and pushed twice when Redis comes back from a snapshot taken before it finished, which the app handles; a lost push token comes back when the app next launches.
  Such a scan may already be a receipt the app filed with its photo, so a restart must never lead to that photo's destruction: `accept` stores the Redis `run_id` (`redis_run_id`), and `claim` and `delete` return `photo_id` only when it matches the running Redis (`scan_decisions._disposable_photo`), since no restart can have rolled back a scan the running process stored itself.
  All three read `INFO server` on the watching connection (`scan_store._served_scan`), so the run ID is the one of the process that applies their write: a restart or failover in between closes the connection.
  A push token registration the backend could not take (a 503, a timeout) does not wait for the next launch: the app tries it again by itself while it is open, and never before the `Retry-After` of a 503.
- **The app acts on the scan routes' answers by itself** (README, What the app relies on), so these hold whatever else changes:
  - A 404, 409 or 410 carries `ErrorOut` (`{"detail": "<a string>"}`).
    The app takes those statuses as the backend's word only with that body, since a host with no app behind it or an offline tunnel answers 404 too; one without it is retried as an error, and never gives a photo a new scan ID or settles a delete.
  - `GET` and `DELETE /scans/{scan_id}` answer 503 only when Redis cannot serve the scan store, never for a photo host problem: `scan_jobs.scan_status` and `discard_scan` raise `ScanUnavailableError` for a `redis.RedisError` alone, and neither calls Cloudinary (`destroy_later` only queues, and logs a publish that fails).
    A 503 or 429 to one of them pauses every scan request of the app, uploads included, where one to `PUT` holds back its uploads alone, so a photo host outage must stay a `PUT` answer.
  - `captured_at` is the receipt's time, not the upload's: a retake, and a new scan ID for the same photo, carry the time of the receipt's first photo, so the push, the app's inbox and the date of a receipt that prints none agree.
- **The minimum Redis is 6.2.5, or 6.0.15 on the 6.0 line**, set by the transactions: a scan whose time to live ends between a transaction's read and its `EXEC` must make Redis refuse the `EXEC`, and older releases apply it (measured: 6.0.8 to 6.0.14 and 6.2.0 to 6.2.4), which makes the scan's key again as a hash with no expiry, written on a stale read.
  `test_a_scan_expired_but_still_in_memory_at_the_write_stays_gone` pins it: it lets a watched scan expire while Redis still holds it (twenty thousand other keys with an expiry keep Redis's active expiry away from it), and fails on 6.2.4; the other expiry tests wait until Redis has removed the scan, which every release the store supports refuses to write over.
  redis-py 8 speaks RESP3 by default, which needs `HELLO` (6.0), and the store's commands need nothing newer.
  A command feature newer than the minimum raises it in the README and here.
- **Fencing.** `claim` moves `queued` to `processing` with a fresh fence and a deadline (hard limit + 60 s); `commit` and `release` only apply while the fence matches, and `delete` replaces the hash with a tombstone, so a worker still reading a deleted scan loses.
  A claim also takes back a scan past its deadline.
  A message with the live claim's own task ID (a copy the visibility timeout put back while the first delivery still waited for a worker child, a redelivery after its child died, or one after its worker lost the broker connection) gets `scan_store.Held` and retries at the deadline, so a live claim is never taken.
- **A failed scan store call never ends a task.** Celery acknowledges a task that raised, which would leave the scan stuck until the phone asks, with no push.
  `process_scan` retries its message when Redis cannot serve the call for now (`tasks._STORE_UNAVAILABLE`: a dropped connection, a timeout, a Redis that refuses writes, or a key other clients kept changing under a transaction, `scan_store.ContendedError`) or on the soft limit outside the read (`tasks.REDIS_RETRY_COUNTDOWN`), and `notify_scan` retries them like a temporary push failure; any other `ResponseError` is a bug and still ends the task.
  A Redis that serves reads and refuses writes (`MISCONF` after a snapshot it could not save, `READONLY` on a replica a failover left at the address, `NOREPLICAS`) is raised by every scan store call with something to write as `scan_store.WritesRefusedError`, before the call has changed anything.
  redis-py has an exception type for `READONLY` only, so `scan_store._redis` goes by the type where there is one and by the error code Redis words the refusal with where there is none (`_REFUSED_WRITE`); `OOM` is not among them, since a default Redis has no `maxmemory`.
  A transaction meets the refusal at its first queued write, which discards it, and redis-py raises that write's error after `Command # n (<the command>) of pipeline caused error: `; a refusal that starts after the writes were queued is an `ExecAbortError` (`Transaction discarded because of: <the refusal>`, `READONLY` included).
  The echoed command holds the key (the owner and the scan ID) and what was written, so `_redis` reads the code after the last such prefix and keeps only Redis's own words in the `WritesRefusedError`, which is logged.
  On the default deployment the broker is the same Redis server, so its writes are refused as well: the worker stops on its refused `BRPOP` ("Unrecoverable error", kombu's doing, whatever the tasks do), the retry cannot be published and the message cannot be acknowledged, so it stays unacknowledged and comes back after the visibility timeout once a worker runs again.
  The retry is what keeps the message where the broker still takes writes: a `CELERY_BROKER_URL` on another server.
  A commit is first tried again within the run (`tasks._insist`, `tasks.STORE_RETRY_PAUSES` apart), and `commit` stores `committed_fence` and acknowledges the same fence again, so a lost reply still queues the push.
  A run can still end after its commit applied (every try's reply lost, or the soft limit right after it), so a message whose `claim` finds the scan finished gets `scan_store.AlreadyFinished` and queues the push again, and for `unreadable` or `failed` the destroy (`tasks._queue_ending`); a push already sent is recorded and Cloudinary answers "not found", so the repeats are harmless.
- **At most 3 claims** (`tasks.MAX_CLAIMS`), counting the ones killed workers lost; a temporary failure (`tasks.classify`) releases the scan and retries after 15 s, then 60 s.
  `unreadable` is a model run with no usable transcription (`UnexpectedModelBehavior`); anything unexpected, or a non-retryable provider 4xx, is `failed` at once.
- **A photo that never becomes a receipt is destroyed** by `tasks.destroy_photo` (`receipts.destroy_photo`, on the default `celery` queue): `cloudinary.uploader.destroy` with the credentials per call and `invalidate=True`; any Cloudinary error is retried 3 times (`tasks.DESTROY_RETRY_COUNTDOWNS`), then logged.
  **Never destroy a `ready` or `needs_review` photo**: the app's pickup deletes those scans, and the photo is the receipt image it files to Settle Up.
  A status alone cannot promise that after a restart from an older snapshot, so a scan an earlier Redis process stored never names its photo (see the `run_id` above).
  Known leftovers stay on Cloudinary: a photo hosted when the web service crashed or Redis failed between the reservation and the accept, a scan that expires unfinished or that a Redis crash loses, a scan stored before Redis last started that ends without a receipt or is deleted unfinished, and a destroy that cannot be queued or keeps failing.
  A destroy is queued through `tasks.destroy_later`, which logs a publish that fails and never fails the request or the scan:
  - by the upload, for the photo it just hosted, when `accept` finds the ID taken since `recognise` (a concurrent upload or a delete), or raises `ContendedError`, which stored nothing;
  - by the worker, after it commits `unreadable` or `failed` (`MAX_CLAIMS` included) and again for every later message that finds such a scan finished, never after `ready` or `needs_review`, and never when the commit lost its claim (the delete destroys it, or another claim still reads it);
  - by `DELETE`, for any scan without a receipt (`queued`, `processing`, `unreadable`, `failed`), since a run can end after its commit without queuing the destroy and the scan may be deleted before a retry finds it: `delete` returns the prior status and `photo_id` from the transaction that writes the tombstone, so a commit between its read and its write makes it read again (it never names a receipt's photo as a `processing` scan's), and `scan_jobs.discard_scan` decides.
- **No periodic jobs.** `GET` and an upload replay re-queue a stuck scan (`queued` with no enqueue for `SCAN_REQUEUE_AFTER`, or `processing` past its deadline).
- **Stored results outlive deploys.** A finished scan's receipt is stored as `OCRReceiptPostOut` JSON for `SCAN_RESULT_TTL` and validated again on every `GET` and replay (`api._scan_out`).
  A backward-incompatible `OCRReceiptPostOut` change (a new required field, a renamed or retyped one) turns every result stored before it into a `failed` scan, which the app uploads again under a new scan ID; deploy the worker before the web service, so new results already carry the change.
- **The push** is its own task (`notify_scan`), so a push retry never reruns OCR; right before sending, `scan_store.claim_push` checks the scan still exists, finished, was not deleted and was not pushed yet, and claims its push for this run: a fence of the run's own (`push_fence`) and a deadline (`push_deadline_ms`, as long as a scan's claim: the hard limit + 60 s).
  A message that finds the push held gets `scan_store.PushHeld`, sends nothing and retries at the deadline (one of its three retries), so a copy of the message never sends while the first delivery may.
  A claim ends in three ways only: it is given back (`release_push`, fenced, after a temporary Expo failure, so the retry claims at once), the push is recorded (`commit_push` sets `pushed_ms` once Expo answered for good, after which no message is handed it), or its deadline passes.
  **Never let a task ID or a retry count take a live push claim**: a copy the visibility timeout puts back has the task ID of the delivery it copies, and a copy of a retry has its retry count too, so nothing a message carries tells its own retry from a copy that runs while the first delivery sends.
  A claim nobody ended therefore delays the push to its deadline, where it used to lose it: a worker child that died while sending (its message is requeued at once and finds the push held), a claim whose reply was lost on every try of the run (`tasks._insist` asks again under the same fence, which `claim_push` answers again), or a claim that could not be given back.
  A whole worker that is killed while sending puts nothing back (see Celery below), so its notify message comes back only after the visibility timeout, long after the claim ended, and that push is 15 to 17 minutes late.
  Only a message with no retry left that finds the push held gives up, with an error log.
  Such a push can arrive twice (the worker that died had sent it), which the app handles; a missing push is silent, so when in doubt the code sends.
  A push is also sent for a result the app already picked up, whenever its `DELETE` has not arrived yet, which is common while the app is open and polling.
  The app hides a scan's push while that receipt is on screen, and a tap on one whose receipt is gone opens the inbox with a notice (README, The push notification).
  A push that was sent but could not be recorded does not fail the run: its retry would send the push again for certain.
  The copy is pure (`notifications.py`), uses the curly apostrophe (allowed in ruff's `allowed-confusables`), and tests pin every string.
  Its time is the `captured_label` the phone uploaded (its own 12- or 24-hour clock), kept in the scan hash beside `captured_at` and returned by `claim_push`; a scan without one falls back to HH:MM of `captured_at`.

### Celery (`settledown/celery.py`)

- The app is configured from Django settings under the `CELERY_` namespace and loaded by `settledown/__init__.py`; the tasks are `shared_task`s with explicit names (`receipts.process_scan`, `receipts.notify_scan`, `receipts.destroy_photo`), which the web service publishes to whatever worker runs, so don't rename them.
- The broker is `REDIS_URL` with DB 2 (`redis_url_with_db`) unless `CELERY_BROKER_URL` is set.
- `notify_scan` is routed to its own `push` queue (`CELERY_TASK_ROUTES`), and `CELERY_TASK_QUEUES` declares `push` before `celery` with `queue_order_strategy: priority`, so a worker's BRPOP looks at pushes first and a push never waits behind queued scans.
  A worker started without `-Q` consumes every declared queue; never start one with `-Q celery`, or pushes are never sent.
- `task_acks_late` + `task_reject_on_worker_lost` + `task_acks_on_timeout = False` redeliver a killed worker's scan.
  A dead child's message is requeued at once, finds the scan `Held` and claims it when the deadline has passed (361 s after the first claim).
  A whole worker that is killed puts nothing back: kombu restores its unacknowledged messages (the scans being read, a push being sent, and every ETA retry it held in memory) only once they are older than `visibility_timeout`, on a sweep a running worker makes about every 100 s (`unacked_restore_interval` x `unacked_restore_throttle`), so 900 to 1000 s after their delivery, unless the app's `GET` re-queues the scan at its deadline first.
  Don't set `task_acks_on_failure_or_timeout`: Celery 5.7 deprecates it with a `CPendingDeprecationWarning`, which fails the suite.
- **A stopped worker needs longer than the hard time limit.**
  SIGTERM, which `uv run` forwards as the container's PID 1, starts Celery's warm shutdown: it takes no more messages, waits for the scans being read (each ends within `CELERY_TASK_TIME_LIMIT`) and puts the ETA retries it holds back on their queues, which took about 2 s after the last scan when measured.
  A SIGKILL before that is the killed worker above, on every deploy.
  So the compose worker has `stop_grace_period: 330s`, which `test_celery.py` pins at the hard limit plus 30 s or more, and the Railway worker needs `RAILWAY_DEPLOYMENT_DRAINING_SECONDS=330` (Railway's default is 0, a SIGKILL right after the SIGTERM; see README, Deployment).
  Raise both with the hard time limit.
- **A lost broker connection never kills a running scan.**
  `worker_cancel_long_running_tasks_on_connection_loss` is not set, which leaves it off: the scans being read finish, and the copy the broker redelivers under the same task ID finds the scan `Held`, looks again at the deadline and finds it finished.
  On, every broker reconnect (a Redis restart, a failover, a dropped connection) killed them, and each was read again only at its claim's deadline, six minutes later, on a second claim and a second model call.
  Celery 6.0 turns the setting on by default, so `test_celery.py` pins the value in effect; when that upgrade fails the test, set it off in the settings.
  While it is off, set or not, the worker logs a `CPendingDeprecationWarning` about that default at every connection loss; don't quiet it by turning the setting on.
- The broker's `visibility_timeout` (900 s) must stay above the hard time limit (300 s) plus the longest countdown (a held claim looks again up to 361 s later), or every retry comes back twice; `test_celery.py` pins the relation.
  An ETA retry still waits unacknowledged for a free worker child, so under load a copy can come back early anyway: the held claim and the push claim make it harmless, not the timeout.
- **One event loop per worker process** (`tasks.worker_loop`, keyed by PID), never `asyncio.run` per task: the `lru_cache`d agent keeps an HTTP client bound to the first loop it ran on.
  When the soft time limit interrupts the loop itself, `worker_loop.run` cancels the scan before the error propagates.
- On macOS, billiard spawns prefork children instead of forking them (Linux forks), so state set up in the parent before the pool starts is not inherited there.

### `SettleUpClient` is the core (`settle_up/services.py`)

Constructed fresh per request.
`__init__` signs in through the Firebase Auth REST API (`settle_up/firebase_auth.py`) and caches the credentials in Redis (~3500s, about 58 min).
`get_groups` / `get_group` / `get_group_members_by_group` hit the Settle Up REST API and cache results for ~24h (`timeout=86500`), **so changes made in Settle Up won't appear until that cache expires.**
Every upstream HTTP call passes `timeout=settings.UPSTREAM_HTTP_TIMEOUT`; ruff's `S113` fails CI if a new one doesn't.
The transaction route can make four of them before it answers (the sign-in, the members, the group, the write), and the app waits 130 s for that route and 15 s a try for the lists.
So a timeout above about 30 s, or a fifth upstream call on that route, outgrows the app's limit: it then reports a transaction that is still being filed as unconfirmed (README, Environment variables).
A missing group (Firebase answers `null`) raises `SettleUpGroupNotFoundError`.

### Receipt allocation (`receipts/allocation.py`)

Pure, integer minor units, and the only place receipt discounts are computed.
The normative rules are in its module docstring and pinned by `receipts/tests/fixtures/allocation-vectors.json`; read both before changing anything.

- **Scope** of each adjustment is resolved from printed numbers: a printed base (`対象金額`) must equal what its items cost at that point in the receipt, and a printed percent must fit its items within one unit.
  The items the model names are only a hint, which is what recovers the misreads seen live (a discount attached to the line above it).
  No printed evidence means the named items or the whole receipt, marked `assumed`; evidence that fits nothing or several things is `unresolved`.
- **Tax lines** are one entry per printed line, and a line without a rate beside lines with one is their total (内消費税等), not more tax.
  Whenever a rate is printed only the lines that print one are added up, and every line only when none does (`_reading`); the app shows a receipt's tax by the same reading, so change the two together.
- **Allocation** is in printed order, by largest remainder with exact integer remainders, ties to the lower `item_order`.
  Don't reuse the app's `allocateMoney` logic: it ranks float remainders and breaks exact ties differently.
- **Reconciliation**: the costs must equal the amount due, or do with one printed tax rate added on top (then `cost` stays pre-tax and `tax_percentage` carries the rate, today's shape), or with the points taken off a total the model read before them; printed per-rate taxable bases must agree.
  Printed tax the app cannot add itself (no rate printed, or several rates whose printed bases single out their items) is spread into those items' costs.
  Printed tax lines that say the prices include or exclude tax rule out the readings that contradict them, including a rate and tax printed without a base, read against the items.
  When prices include tax and every rate prints its base, some items must make up each base (one unit of slack per line spread over several items); if none do, lines placed on the model's word go back to review.
  A surcharge that repeats the printed tax total is tax read twice and goes to review, whatever items the model read it under; when a person then chooses its items and the receipt adds up without it, the correction is a 422 asking them to remove it, since no choice of items can settle it.
- **Bounded work**: exact searches over item sets share one step budget per allocation (`_SEARCH_STEPS`) and give up by failing closed; the per-rate base check builds one bitset per allocation, at most `2 * _MAX_GROUP_TARGET` bits wide, and skips any item larger than it; amounts and line counts are capped (`MAX_AMOUNT`, `MAX_ITEMS`, ...), and the corrections schema caps its lists, so a crafted body cannot tie up a worker.
- **Fail closed**: `needs_review` or `mismatch` allocates nothing and every `cost` is 0, which the installed app's check always rejects (it refuses a subtotal of 0).
  Don't return printed prices there: they can add up to a misread total (the subtotal before a coupon) and would be filed as is.
  `receipts/tests/client_gate.py` restates that app check, and the vectors assert it accepts exactly the reconciled results.
- Redeemed points always reduce what the group splits, whether printed as a discount or as a payment.

### Transaction money (`settle_up/splitting.py`)

The transaction money logic lives in `settle_up/splitting.py` (pure functions, wrapped by `SettleUpClient._compute_transaction` / `_compute_weights`).
Understand both before touching anything financial:

- **`compute_member_totals()`** turns per-member items + shared items + a tax % + the trusted `total_amount` into `{member_id: amount_owed}` (in the group's currency).
  It does not know whether the receipt's printed total already includes consumption tax, so it *infers* it: `should_compute_tax` is an **exact float `==` comparison** of `(pre-tax items + computed tax + shared) == total_amount`.
  If equal, tax was excluded and gets added to everyone; if not, tax is assumed already baked in and is not added.
  This is held together by `round(_, 2)` on every tax term; those rounds are load-bearing, not cosmetic, and `test_every_tax_term_rounds_to_cents` pins them.
- **`compute_weights()`** reduces the per-member totals to the smallest integer ratio (`round(s*100)` then divide by the GCD).
  In `create_transaction`, those GCD-reduced weights go into the transaction's `forWhom`, while `whoPaid` carries the **full `total_amount`** as the payer's weight; don't conflate the two.
  The currency comes from the group document (`convertedToCurrency`, strict access) with an identity `exchangeRates` map.

### Constraints baked into the current model (don't assume otherwise)

- On the transaction endpoint, tax is a single scalar applied **all-or-nothing**.
  Scans with mixed rates work when tax is inside the prices (the costs already carry it); tax added on top at several rates, or a deduction after tax, does not reconcile and goes to review.
- The transaction endpoint trusts `total_amount` and never checks it; the scan endpoint reconciles every scan against the printed totals before returning it.
- The float-`==` tax heuristic means a one-unit rounding drift can silently flip the entire tax decision.
  Be careful changing any rounding or the comparison.
- Transactions are filed in the group's currency, but there is **no FX conversion**: a receipt denominated differently from its group is recorded unconverted.
  A scan reports the currency it is printed in (`currency`, an ISO code or null, normalized in `services._currency_code`), so the app can start in a group with that currency and warn when the chosen group's differs; nothing server-side compares them.
  The codes it reports are a hand-kept ISO 4217 list (`services._CURRENCY_CODES`), so a new currency reads as null until it is added there; the response only checks the shape, so results stored before a change stay readable.
  Because the group document is cached ~24h, a currency changed in Settle Up stays stale here for up to a day, and that staleness affects money, not just display.

### Architecture contracts (`[tool.importlinter]` in `pyproject.toml`)

CI does not run these; check them locally with `uv run lint-imports` before changing imports between modules.

- The apps never import `settledown`, and `receipts` and `settle_up` never import each other.
- Inside each app, a module may only import the layers below it, and siblings separated by `|` may not import each other:
  - `receipts`: `api` > `scan_jobs` > `tasks` > `services` > `ocr | image_hosting | schemas | scan_store | expo_push` > `allocation | llm7 | notifications | scan_decisions` > `transcription`.
  - `settle_up`: `api` > `services` > `schemas` > `splitting | firebase_auth` > `dto`.
- `receipts.allocation`, `receipts.notifications`, `receipts.scan_decisions` and `settle_up.splitting` must not import Django, ninja, `requests`, Celery, Redis, or any SDK, which is why `splitting` types its inputs structurally (`MemberCost` protocol) instead of importing `schemas.UserTransactionSchema`, and why `receipts/transcription.py` must stay Django-free.

A new module is unchecked until it is listed in its app's layers; a new pure module also belongs in the purity contract's `source_modules` and the strict mypy override.

## Gotchas

- **Every warning is an error in tests** (`filterwarnings = ["error"]`).
  A dependency upgrade that deprecates something we call fails the suite; fix the call (as with ninja's `Status(204, None)`), don't blanket-ignore.
- **Coverage must stay at 100%** (lines and branches, `fail_under = 100`), so new code ships with tests.
- **`openapi.json` is a committed snapshot.** Any change to routes or schemas fails `test_openapi_schema.py` until you regenerate it, so every contract change shows up in the diff.
- **Pydantic `Field` defaults must be keywords** (`Field(default=None, ...)`): mypy reads ninja schemas through `dataclass_transform`, which ignores a positional default and then reports the field as required.
- **Upgrade pydantic-ai and openai together.** `pydantic-ai-slim<2` targets the openai 2.x SDK, so `openai` is capped `<3`.
- **`LLM7ChatModel._process_response` is marked `@override`**, so mypy fails if pydantic-ai renames the hook it patches.
- Live OCR tests read `OPENROUTER_API_KEY` from `.env`; they are deselected by default, so a stale local key no longer breaks `uv run pytest`.
- **Multipart on PUT goes through `settledown.middleware.put_form_bodies`**, which makes `request.POST` and `request.FILES` parse a PUT body as Django parses a POST's, on first read: by ninja's form and file parameters, after the bearer check.
  ninja's own `fix_request_files_middleware` is off (`NINJA_FIX_REQUEST_FILES_METHODS = set()`, which also stops ninja requiring it for a `File` on PUT): it parsed every non-JSON PUT, PATCH and DELETE body before routing and auth, so a multipart body sent to a JSON route was a 500.
  A multipart body that cannot be parsed is a 400 (`settledown/api.py`'s `MultiPartParserError` handler).
- **The broker has its own socket timeouts** (`socket_connect_timeout` and `socket_timeout`, 5 s, in `CELERY_BROKER_TRANSPORT_OPTIONS`): kombu's default is none, so a publish to a broker that drops packets or stops answering held an upload request for minutes or for good; the read timeout must stay above kombu's 1 s BRPOP timeout.
- **`settledown.asgi.application` answers the ASGI lifespan protocol itself** and passes every other scope to Django, which refuses lifespan; without it Hypercorn logs "ASGI Framework Lifespan error" at every start.
  Nothing runs at startup or shutdown, so the wrapper only acknowledges both.
- **A scan store transaction goes through `scan_store._transact`, never `redis.Redis.transaction()`**, which retries every `WatchError`, without end.
  redis-py also raises `WatchError` when the watching connection fails, with the failure as its context, including after Redis applied an `EXEC` whose reply was lost; `_transact` raises that failure and never decides again, since a second decision would read the call's own write as another call's: an upload's `accept` would answer a replay, and the upload would destroy the photo of the scan it had just stored.
  `test_an_accept_whose_reply_was_lost_stores_the_scan_once` loses a real `EXEC` reply, so it fails if a redis-py upgrade changes how that is raised.
  A changed key's `WatchError` is raised outside any redis-py handler, so its context is whatever the caller is handling, a Redis error of the caller's included; `_transact` reads a context as the call's failure only when it is not the exception the caller was handling when the call began (`sys.exception()`), and `test_a_token_registered_while_the_caller_handles_a_timeout_is_kept` pins that on a real Redis.
  Its pipeline (`_Transaction`) closes a connection that still watches instead of sending it `UNWATCH`: redis-py's own reset connected again to a stalled Redis after the first timeout, twice, so one call took three socket timeouts and never gave its connection back, where the app's upload limit counts one.
  It refuses, with `ImproperlyConfigured`, a connection that both checks its health and retries (`_refuse_replaceable`): redis-py replaces such a connection mid-transaction with one that watches nothing, and a write lands on a stale read; keep `REDIS_URL` and `CACHES` free of that pair.
- **Celery has no inline types:** `celery-types` (dev) provides them, and its `push_request` stub wrongly types the request fields as the task's parameters, so tests push requests through an untyped helper.

## Testing

Tests live in each app's `tests/` package, and the project wiring's in `settledown/tests/` (bearer auth, the OpenAPI snapshot, the server entrypoints, the Celery configuration).
`settle_up/tests/conftest.py` provides the `settle_up_client` fixture: a real `SettleUpClient` with `firebase_auth`, `requests`, and `cache` patched, so no login/network/Redis happens.
The fixture routes the mocked `requests.get` **by URL**: `groups/{id}.json` resolves to a mutable `group_json` (default `GROUP_INFO`, currency JPY) that tests change in place to simulate another currency; every other URL falls through to the shared `return_value`.
The mocked `requests.post` answers with a real `requests.Response` (`firebase_answer(200, {"name": "tx-1"})`), because a `MagicMock` response is always `ok`; build error answers with `firebase_answer` too.
The mocked members endpoint returns exactly **Member 1 and Member 2** (`GROUP_MEMBERS`), and the split-related assertions in `test_transaction.py` depend on that two-member group.

- `test_transaction.py` exercises `_compute_transaction()` across tax-included / tax-excluded / shared-split / fractional-tax / cent-rounding scenarios.
- `receipts/tests/test_allocation.py` runs every golden vector through conversion, scope resolution, allocation, reconciliation and the app-check restatement; `receipts/tests/scans.py` builds model transcriptions from the same vectors for the other tests.
  Expected results in the vectors are worked out by hand, never pasted from the code's output.
- `test_ocr_validator.py` drives the real agent loop offline with a scripted `FunctionModel` and pins the number of model requests per scan.
- `test_ocr_agent.py::TestWireSchema` captures what each provider path sends the model (via `httpx.MockTransport`) and asserts every transcribed field is required with no default; on the Gemini path a default would make it silently optional.
- Each app's `tests/test_api.py` drives its routes through Django's test `Client` (URL conf, middleware, auth) with the outbound boundaries mocked.
  A test that patches `cloudinary_upload_file` must patch `catbox_upload_file` too: the fallback catches every exception, including a failed assertion inside the Cloudinary mock, and would otherwise make a real catbox upload.
  `receipts/tests/test_api.py` backs this with an autouse fixture that fails any test reaching the real catbox upload.

- **Tests marked `redis`** (`test_scan_store.py`, `test_scan_api.py`) use the `redis_db` fixture (`receipts/tests/conftest.py`): a real Redis at `REDIS_TEST_URL` (default `redis://127.0.0.1:6380/15`), flushed before and after each test, also installed as the cache the scan store runs on.
  **It must be a server of the tests' own, never a spare database on the app's**: the `refusing_writes` fixture (`conftest.REFUSALS`) has the whole server serve reads and refuse writes inside a `with` block, as too few replicas (`NOREPLICAS`, with `min-replicas-to-write`) or as a replica (`READONLY`, with `REPLICAOF` a master that is not there), which every database on it feels, the app's cache and broker included.
  `MISCONF` needs a Redis started for it, so it is tested with the server's own message.
  A test never calls `config_set` or `REPLICAOF` itself: anything server-wide goes through a fixture like that one, which depends on `redis_db` (so the guard ran) and puts the server back as it found it, never at a fixed value, however its block ends (`test_refusing_writes.py`).
  `pause_redis` stalls the whole server the same way, with `CLIENT PAUSE`, which ends by itself, and the test waits for it to end with a `PING`, which waits out the pause like any command; `CLIENT UNPAUSE` would end it no sooner, and Redis 6.0 does not have it.
  Nothing the redis tests send is newer than the store's minimum Redis, so they can check any release it supports; keep it so.
  **Never let a block put the refusing state back**: one that finds the server refusing in its way already changes nothing and puts nothing back (`conftest._for_the_block`), since that refusal is another block's (one it is inside of, or a second test run's) and putting it back after that block ended left the server refusing writes for good.
  Only a run killed inside a block leaves it so, and `redis_db` then fails every redis test with the commands that put the server back, without a traceback (`conftest.empty`), where the flush used to end each on Redis's bare error.
  What `redis_db` does to the server before a test is a plain function, `conftest.an_empty_database`, which `test_refusing_writes.py` calls while the server refuses writes; keep it there, since a fixture's own lines have run before its test starts and no test can show them such a server.
  They skip with the reason when no Redis answers, and fail instead with `REQUIRE_REDIS=1` (CI); the fixture refuses database 0 and every database of a server the app's `REDIS_URL` or broker reaches, comparing servers by their `run_id` rather than URLs by text, so `127.0.0.1` for `localhost` cannot slip past it (`test_redis_guard.py`), and an app server that does not answer (CI) is no match.
  That is all the guard can see, so the server is shared with nothing else, and with no second test run at the same time.
  Coverage reaches 100% without them: `scan_store.py`'s Python side has mocked tests too, its transactions run on a scripted Redis that records what they send (the `transacted` fixture), and `lookup`'s one reading on `read_at_once`.
  `TestTransactionsOnRedis` puts something between a transaction's read and its write on the real Redis: another client's write, a `CLIENT KILL` of the watching connection, writes that never stop, a stall, and a connection redis-py could replace; it also stalls `lookup`'s reading.
  `TestScanTransactionsOnRedis` does it with the scan calls themselves, through `_on_read` and `_once`: another call on the same scan (two claims, two accepts, two push claims, a commit and a delete either way round), the scan's expiry (once Redis has removed it, and while it still holds it), and an `EXEC` reply lost after Redis applied it (`_exec_reply_lost`).
  `test_scan_decisions.py` holds what each call decides, state by state, with no Redis.
- `receipts/tests/conftest.py` also fails any receipts test that would publish a real Celery message (the broker is the developer's own Redis); a test that queues a task patches `receipts.scan_jobs._publish`, `destroy_later` (in `scan_jobs` and in `tasks`, which each hold their own reference) or the task's `delay`.
  It also fails any receipts test that reaches the real Cloudinary API (`cloudinary.uploader._http.request`): the settings read `.env`, so real credentials are loaded in tests.
- `test_tasks.py` runs the tasks through `.run` with a pushed request and `retry` patched, and the `worker_loop` fixture gives each test its own loop, closed afterwards (an unclosed loop is a `ResourceWarning`, which fails the suite).
- `test_scan_api.py` runs a scan from upload to pickup on a real Redis and checks the background result equals the synchronous route's body.
  Its `TestPushOnRedis` runs the notify message's deliveries on that Redis: a claim whose reply was lost, a claim that could not be given back, a copy that runs while the first delivery sends, and a worker that died.
  Its `TestRefusedWritesOnRedis` runs both tasks while that Redis refuses writes (`refusing_writes`): a scan claim, a commit and a push claim that are refused, then served.

pytest is configured in `pyproject.toml` (`DJANGO_SETTINGS_MODULE=settledown.settings`, `testpaths`, `-m "not live"`, strict markers/config, the `live` and `redis` markers).

## CI

`.github/workflows/` has three workflows (details in README → Continuous integration):

- `ci.yml` (PRs and `main`): lint (ruff, actionlint), mypy, pytest with the coverage gate, Django `check` + `makemigrations --check`.
  The test job has a `redis:8` service container (pinned by digest) on port 6380, never the app's default 6379, so an unmocked cache or broker call still fails in CI; it runs with Redis's default configuration, and `REQUIRE_REDIS=1` makes the `redis` tests mandatory.
  The `CI passed` job aggregates them for branch protection.
- `security.yml` (PRs, `main`, weekly): pip-audit.
- `nightly.yml`: latest-dependencies canary (`uv lock --upgrade`, then the tests and mypy), with the same Redis service and `REQUIRE_REDIS=1` as the test job, so the `redis` tests run on the newest redis-py, kombu and Celery; keep the two jobs' Redis setup in sync.
  Live OCR tests (`-m live`) run only locally.

All actions are pinned to exact version tags (e.g. `astral-sh/setup-uv@v10.3.3`), not commit SHAs.
Container images are pinned to digests.
Keep the lint/format commands here, in CI, in `.pre-commit-config.yaml`, in the README, and in the `.claude/settings.json` edit hook in sync.
That hook runs `ruff check --fix` then `black` on every edited `.py` file; `bash scripts/verify-format-hook.sh` checks it still works.
