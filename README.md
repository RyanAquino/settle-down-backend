# settledown

> Receipt-splitting backend that extracts expenses from photo receipts via OCR and files them into Settle Up groups with tax-aware cost apportionment.

settledown is a Django REST API that turns a photo of a receipt into a settled group expense. It processes receipt images, extracts itemized costs via multimodal LLM analysis (with Japanese-to-English translation), and automatically creates transaction records in [Settle Up](https://settleup.io/). It handles group-based expense splitting with support for shared items, per-person itemization, and all-or-nothing tax computation, caching Settle Up group and member data in Redis to minimize Firebase API calls.

A receipt can also be scanned in the background: the app uploads the photo, which is hosted on Cloudinary, a Celery worker reads it even if the app is closed, and the result waits in Redis until the app picks it up, with a push notification when it is ready.

## License

This project does not currently include a LICENSE file.
As such, it is **UNLICENSED**: no usage, distribution, or modification rights are granted by default.
Add a standard license (MIT, Apache 2.0, etc.) if you intend to make it reusable.

## Features

- OCR receipt image processing with bilingual (Japanese/English) text extraction
- Background receipt scans on a Celery worker, with their state in Redis and an Expo push notification for each result
- AI-powered line-item transcription; per-item, subset, coupon and points discounts are allocated to items in pure code and reconciled against the printed totals
- Two-tier expense allocation: per-member itemization plus shared item splitting
- Tax computation with floating-point equality verification against the declared total
- Receipt image hosting via Cloudinary, with a catbox.moe fallback for synchronous scans; a background scan's photo that never becomes a receipt is destroyed again
- 24-hour Redis cache of Settle Up groups and group members
- Firebase authentication for the Settle Up service account
- Transaction weight computation via GCD-based rational simplification

## Architecture

settledown exposes a [Django Ninja](https://django-ninja.dev/) API under the `/api` prefix, composed of two routers: a receipts router (OCR extraction and background scans) and a settle-up router (groups, users, and transactions).
The API delegates to external services for AI, translation, image hosting, group/member metadata, caching and push notifications.
A Celery worker, run from the same image, reads the photos of background scans.
There is no application database: all state lives in Firebase (Settle Up), Redis, or the client.

```
                         +-----------------------------+
                         |          Client             |
                         +--------------+--------------+
                                        | HTTP (Bearer auth)
                                        v
                    +-------------------------------------------+
                    |      settledown API  (/api, Ninja)        |
                    |                                           |
                    |  /v1/receipts/      (receipts router)     |
                    |  /v1/settle-up/     (settle-up router)    |
                    +----+--------+---------+---------+----+-----+
                         |        |         |         |    |
          +--------------+        |         |         |    +---------------+
          v                       v         v         v                    v
   +-------------+      +-----------------+  |   +-----------+      +--------------+
   | OpenRouter  |      | Google Translate|  |   |  Redis    |      | Firebase /   |
   | (Gemini)    |      | (googletrans)   |  |   |  cache,   |      | Settle Up    |
   | Pydantic AI |      +-----------------+  |   |  scans,   |      | (REST)       |
   +-------------+                           |   |  broker   |      +--------------+
                                             v   +-----------+
                                 +-----------------------+
                                 | Cloudinary (primary)  |
                                 | catbox.moe (fallback) |
                                 +-----------------------+
```

### Flow 1 - OCR Receipt Processing

1. The client uploads a receipt image to `POST /api/v1/receipts/receipt-items/`.
2. The endpoint initializes a Pydantic AI agent backed by the OpenRouter provider (default `google/gemini-3-flash-preview`, via `get_openrouter_receipt_agent`). An alternate OpenAI/LLM7 factory (`get_receipt_agent`) remains available.
3. The agent receives a system prompt plus the image, and **transcribes** the receipt: printed item prices, every printed line that changes the amount to pay (discounts, coupons, points, surcharges, each with its printed amount, percent, base amount and the items it names), the tax lines and the amount due.
   It never subtracts a discount or computes a total.
4. The agent calls a `translate_jp_to_en_text` tool as needed for English names.
5. `receipts/allocation.py` does the money math in integer minor units.
   It resolves which items each line applies to from the printed numbers (a printed base amount or percentage), applies the lines in printed order by largest remainder, and reconciles the result against the printed amount due and tax lines.
6. The output validator asks the model to read again only when a transcription cannot be read as money, and at most once more when it does not add up; the run returns the best attempt, not the last.
7. The receipt image is uploaded to Cloudinary; on failure, it is uploaded to catbox.moe.
   The upload runs in a worker thread, so it never blocks the event loop.
8. The API returns the items with `cost` set to what each line cost after every discount, plus shop names, tax %, the total paid, date, and image URL.
   A scan that does not reconcile allocates nothing (every `cost` is 0), so the app cannot file a guessed split; the review fields say why.

Background scans (Flow 3) run the same read, allocation and response (`receipts.services`), so both return the same result; only where the photo is hosted differs.

### Flow 2 - Transaction Creation

1. The client `POST`s the OCR results and member allocations to `POST /api/v1/settle-up/transactions/`.
2. `SettleUpClient` signs in through the Firebase Auth REST API (`settle_up/firebase_auth.py`); the token is cached ~58 min in Redis.
3. Per-member itemized costs are aggregated from the `user_receipt_items` list.
4. Tax is added per member **only if** validation passes: `member items + member taxes + shared items + shared taxes == total_amount` (float equality, all-or-nothing).
5. Shared items are split evenly across the group's active members (fetched from the Settle Up cache); a member Settle Up marks inactive is left out, as it is from the member list.
6. Integer weights are computed via GCD reduction on the final per-member totals.
7. A single-item transaction is `POST`ed to Settle Up. `whoPaid` contains the full `total_amount` as the payer's weight, while `forWhom` contains the GCD-reduced per-member weights; `currencyCode` is the group's own currency, with an identity `exchangeRates` entry.
8. Settle Up returns the transaction ID.

### Flow 3 - Background receipt scans

1. The app generates a scan ID (a UUID) and uploads the photo with `PUT /api/v1/receipts/scans/{scan_id}`, naming its installation in `X-Installation-Id`.
2. The web service first looks the scan ID up in Redis: a known ID is answered from there (a replay, a conflict or a deleted scan), and nothing is hosted.
   A new ID is reserved for a minute, so a Redis that cannot take writes fails the upload before its photo is hosted.
   A new scan's photo is hosted on Cloudinary, and one Redis transaction stores a `queued` scan with the photo's URL and public ID; Redis never holds the photo itself.
   The web service then publishes a Celery message, stamps the scan with the time it was queued, and answers `202`.
   Anything short of that is a `503` with `Retry-After`, and the app uploads the same photo again, which is a replay rather than a second scan.
   A photo Cloudinary refuses (over the plan's size limit, or not an image it can read) is a `413` instead, since no upload of it can succeed, and the app asks for another photo.
3. A worker claims the scan (`queued` to `processing`, with a fresh fence token and a deadline), downloads the photo from Cloudinary, reads and allocates it as Flow 1 does, and commits `ready`, `needs_review`, `unreadable` or `failed`.
   The receipt's image is the photo the upload hosted, so nothing is uploaded again.
   The commit only applies while the fence still matches and the scan was not deleted.
4. A separate task sends the push notification to the installation's Expo push token, if it registered one.
5. The app picks the result up with `GET /api/v1/receipts/scans/{scan_id}`, saves it, and deletes the scan; unclaimed results expire after 7 days.

```
  App --PUT photo--> API --new scan ID: host--> Cloudinary
                      |
                      +--accept, publish--> Redis: scan + photo URL (DB 1), message (DB 2)
                                                         |
                                    Celery worker <------+
                                      | claim (fence) -> download from Cloudinary -> OpenRouter
                                      | commit (fence) -> Redis
                                      +-> push task -> Expo push API -> the phone
                                      +-> destroy task -> Cloudinary (unreadable or failed)
  App --GET--> API --> Redis (re-queues a stuck scan)
  App --DELETE--> API --> tombstone (and a destroy task if the scan had not finished)
```

The scan state in Redis is the source of truth, and a Celery message is only a hint to look at it.
A worker child that dies has its message put back at once; the redelivered message finds the scan held, and takes it back once the claim's deadline (the hard time limit plus a minute) has passed, so it never touches a claim that may still commit.
A whole worker that is killed puts nothing back: the broker hands its messages out again only once they are older than its visibility timeout (15 minutes), which a running worker checks about every 100 seconds.
The scan it was reading is then read again 15 to 17 minutes after it was claimed, and the retries it was holding for later wait as long.
The app's status check does not wait for that: it queues the scan again as soon as the claim's deadline has passed.
A worker that is given the time to stop loses nothing, which is why its stop grace period matters (see [Deployment](#deployment)).
A temporary failure (model provider, network, a photo download that timed out or got a `408`, a `429` or a `5xx`, the soft time limit) is retried twice, 15 and 60 seconds later; a scan gets at most three claims, then ends `failed`.
A photo download that gets any other `4xx` means the photo is gone from Cloudinary, and the scan ends `failed` at once.
A worker that cannot reach Redis to claim, release or commit a scan retries the message 30 seconds later instead of dropping it, and so does one whose Redis refuses writes for the moment (a snapshot it could not save, or a replica left at the address by a failover).
A worker that loses its connection to the broker lets the scans it is reading finish; the message the broker then hands out again finds the scan held by the run still reading it, and finished once the claim's deadline has passed.
A commit is first tried again within the run, and the scan store acknowledges the same fence committing twice, so a commit whose reply was lost still sends the push.
A run that ends after its commit applied (every reply to it lost, or the soft time limit) leaves the push and the destroy to the retried message, which finds the scan finished and queues them.
There are no periodic jobs: a status check or an upload replay queues a stuck scan again (one `queued` for 10 minutes, or `processing` past its deadline).

A photo that never becomes a receipt is destroyed on Cloudinary, with its CDN copy, by a `destroy_photo` task (a failure is retried three times, after 30, 120 and 300 seconds, then logged):

- the photo an upload hosted when another request took its scan ID first (a concurrent upload, or a delete);
- the photo of a scan that ended `unreadable` or `failed`, once the worker has recorded that, and again by any later message for the scan;
- the photo of a scan deleted without a receipt: still `queued` or `processing`, or `unreadable` or `failed` (whose photo is usually gone already; destroying it again changes nothing).

A `ready` or `needs_review` scan's photo is never destroyed: it is the receipt's image, which the app files to Settle Up.
Nor is the photo of a scan stored before Redis last started: a restart from an older snapshot can bring back as unfinished a scan the app already picked up, so only a scan the running Redis stored itself has its photo destroyed.
A destroy task that cannot be queued is logged and never fails the upload, the delete or the scan.
A photo stays on Cloudinary when the web service hosted it but could not store the scan (it crashed, or Redis failed after the reservation; the retry hosts the photo again), when a scan expires unfinished or Redis loses it, when a scan stored before Redis last started ends without a receipt or is deleted unfinished, and when a destroy task cannot be queued or keeps failing.

Redis runs with its default configuration, which saves a snapshot now and then and does not write each change to disk as it happens.
A graceful restart keeps every scan and push token when Redis can save its snapshot to a volume.
A crash loses what changed since the last snapshot, and a restart without a volume loses everything:

- A scan in flight is gone, and its status check is a `404`.
  The app keeps the photo until it has picked up the result, so it uploads the photo again under a new scan ID at its next status check, which it makes while it is open; the lost scan gets no push.
- A scan can be read again and pushed twice when Redis comes back from a snapshot taken before it finished, which the app handles (see [The push notification](#the-push-notification)).
  Its photo is kept whatever the second read finds, since the app may already have filed the receipt with it.
- A lost push token comes back when the app next launches and registers it again; until then its scans finish without a push, and the app picks them up when it is opened.
  A registration the backend could not take is another matter: the app tries that again by itself (see [`PUT /api/v1/receipts/push-token`](#put-apiv1receiptspush-token)).

## Tech Stack

| Component | Purpose |
| --- | --- |
| Django 5.2 LTS | Web framework; Ninja router for async REST endpoints |
| Django Ninja | Async REST framework with schema validation |
| Pydantic | Data validation and serialization for OCR output and API schemas |
| Pydantic AI (`pydantic-ai-slim`) | Agent framework wrapping OpenAI-compatible providers (OpenRouter, OpenAI/LLM7) for structured LLM output |
| django-redis | Redis cache backend for tokens and metadata |
| redis-py | The background scan store: optimistic transactions (`WATCH`, then `MULTI`/`EXEC`) on the cache's Redis |
| Celery | The background scan worker and its Redis broker |
| requests | HTTP client for Firebase Auth, the Settle Up REST API and image uploads |
| cloudinary | Cloudinary Python SDK for image uploads and deletions |
| googletrans | Google Translate wrapper for Japanese-to-English translation |

## Prerequisites

- **Python 3.14**, pinned in `.python-version`; `uv sync` downloads it if it is missing
- **[uv](https://docs.astral.sh/uv/)** package manager
- **Redis** (the cache backend is required for token and metadata caching); background scans need Redis 6.2.5 or later (6.0.15 or later on the 6.0 line), with its default configuration (see [Deployment](#deployment))
- Credentials for the external services used by the app: an LLM API key, Cloudinary credentials, and Settle Up / Firebase credentials (see [Environment variables](#environment-variables))

## Getting Started

### Installation

```bash
# Install all dependencies, including the dev group (pytest, ruff, mypy, ...).
# uv installs the dev dependency-group by default.
uv sync

# Runtime dependencies only (production parity)
uv sync --no-dev

# Install the git pre-commit hook (black + ruff check on every commit)
uv run pre-commit install
```

> Django migrations are optional - the app has no database models (each app's `models.py` is empty and there are no application migrations). Only Django's built-in apps would migrate. Run the following only if you need Django's built-in tables:
>
> ```bash
> uv run python manage.py migrate
> ```

### Environment variables

All variables are optional and default to an empty value unless noted otherwise.

| Variable | Required | Description | Default |
| --- | --- | --- | --- |
| `LLM_API_KEY` | No | API key for the OpenAI/LLM7 OCR provider (`get_receipt_agent`) | _(empty)_ |
| `OPENROUTER_API_KEY` | No | API key for the OpenRouter OCR provider (`get_openrouter_receipt_agent`); the OCR endpoint uses this by default | _(empty)_ |
| `OPENROUTER_MODEL` | No | Model id sent to OpenRouter for the OCR flow | `google/gemini-3-flash-preview` |
| `CLOUDINARY_API_SECRET` | No | Cloudinary API secret for image management | _(empty)_ |
| `CLOUDINARY_API_KEY` | No | Cloudinary API key for image management | _(empty)_ |
| `CLOUDINARY_CLOUD_NAME` | No | Cloudinary cloud the receipt photos are uploaded to; it must be the account the key and secret belong to, or every synchronous scan's photo falls back to public catbox.moe and every background scan upload is a `503` (`CLOUDINARY_URL` is not read) | `dpbqobzo9` |
| `SETTLE_UP_API_KEY` | No | Firebase web API key used to sign the Settle Up account in (Firebase Auth REST) | _(empty)_ |
| `SETTLE_UP_API_DOMAIN` | No | Host of Settle Up's Firebase Realtime Database (e.g. `settle-up-live.firebaseio.com`) | _(empty)_ |
| `SETTLE_UP_USER` | No | Username for Settle Up API authentication | _(empty)_ |
| `SETTLE_UP_PASSWORD` | No | Password for Settle Up API authentication | _(empty)_ |
| `UPSTREAM_HTTP_TIMEOUT` | No | Seconds any single upstream HTTP call (Firebase, Settle Up, image hosts) may take; the app's own time limits are sized from the default (see below) | `30` |
| `RECEIPT_IMAGE_MAX_BYTES` | No | Largest receipt photo the scan reads, in bytes; a larger one is refused with `413`. The Cloudinary plan has a limit of its own (see below) | `20971520` (20 MiB) |
| `REDIS_URL` | No | Connection string for the Redis cache backend (django_redis), which also holds the background scans. Its query must not turn on both a health check and retries (`health_check_interval` with `retry_on_timeout`): redis-py then replaces a connection in the middle of a transaction, so the scan store refuses it | `redis://localhost:6379/1` |
| `CELERY_BROKER_URL` | No | Broker of the background scan worker; set it when `REDIS_URL` is not a `redis://` or `rediss://` URL | `REDIS_URL` with database `2` |
| `SCAN_RESULT_TTL` | No | Seconds a finished scan's result, and a deleted scan's tombstone, are kept | `604800` (7 days) |
| `SCAN_REQUEUE_AFTER` | No | Seconds after which a status check or upload replay queues a `queued` scan again | `600` |
| `EXPO_ACCESS_TOKEN` | No | Sent as a bearer token to Expo's push API, when Expo push security is enabled | _(unset)_ |
| `APP_AUTH` | No | Bearer token clients must send; when unset, every request is rejected | _(empty)_ |
| `DJANGO_SECRET_KEY` | Yes, in production | Django `SECRET_KEY`; the fallback is an insecure key meant only for local development | _(insecure dev key)_ |

Two of these are tied to values that live elsewhere:

- **`UPSTREAM_HTTP_TIMEOUT` and the app's time limits.**
  The app (the `settle-down` repository) gives up on a request after a time it sized from the default of 30 seconds, so raise its limits before raising this.
  `POST /api/v1/settle-up/transactions/` can make four upstream calls before it answers (the sign-in, the group's members, the group and the write), each up to this long, and the app waits 130 seconds for it.
  Above about 30 seconds the app can give up on a transaction that is still being filed, and reports it as unconfirmed.
  A new background scan is answered after up to four tries to connect to Cloudinary, 5 seconds each (`CLOUDINARY_CONNECT_TIMEOUT` in `receipts/image_hosting.py`), and one read of up to this long.
  The app's limit on an upload is the time to send the photo at about 0.5 Mbps, plus 60 seconds for the answer (`uploadAnswerTime` in its `utils/scan-api.ts`): those 50 seconds, 5 for a Redis or broker call that times out, and 5 for the answer to travel.
  The defaults use all of that minute, so raising this timeout, the connect timeout or the SDK's retries needs the app's value raised first.
  A phone that gives up sooner never sees the `503` and its `Retry-After`, and sends the whole photo again seconds later.
  The app gives the list routes (`groups/`, `users/`) 15 seconds a try and then asks again, which finds whatever the earlier try has cached by then.
- **`RECEIPT_IMAGE_MAX_BYTES` and the Cloudinary plan's image size limit.**
  The two are independent, and nothing here reads the plan's limit.
  A background scan's photo under this setting and over the plan's limit is received in full and sent to Cloudinary before it is refused with the same `413`, whose `detail` then says only that the photo host refused it.
  Setting this to the plan's limit refuses such a photo before it is hosted, with a `detail` that names the limit in bytes.
  It also applies to `POST /api/v1/receipts/receipt-items/`, which reads a photo of any size up to this setting and hosts one Cloudinary refuses on catbox.moe.

### Running locally

```bash
# Django development server
uv run python manage.py runserver 0.0.0.0:8000

# Production-style ASGI server with Hypercorn
uv run hypercorn --bind 0.0.0.0:8000 settledown.asgi:application

# The background scan worker, in a second terminal
uv run celery -A settledown worker --concurrency 2 --loglevel INFO
```

The API listens on port **8000**.
Background scans need the worker running, Redis (`docker compose up redis` starts one) and working Cloudinary credentials, since each new scan's photo is hosted there.
On macOS, Celery's prefork pool spawns its children instead of forking them; on Linux, as in production, it forks.

### Running with Docker

The simplest way to run the app together with Redis and the background scan worker is Docker Compose:

```bash
# Build and start the app, the worker and Redis
docker compose up --build
```

The `worker` service runs `celery -A settledown worker --concurrency 2` from the same image, with the same environment as the app.
Compose gives it 330 seconds to stop (`stop_grace_period`), above a scan's hard time limit, so `docker compose stop`, `restart` and `up --build` let the scans being read finish instead of killing them (see [Deployment](#deployment)).

The image holds no secrets: `.env` is excluded from the build, and Compose passes it to the app at run time when there is one, so `APP_AUTH` and the upstream credentials come from it.
Compose parses `.env` itself and expands `$` in unquoted and double-quoted values, so single-quote a value that contains `$`; `load_dotenv` reads single quotes the same way.
Inside a container, `localhost` is the container itself, so `docker-compose.yml` points the app at the `redis` service with `REDIS_URL: redis://redis:6379/1`, which takes precedence over a `REDIS_URL` in `.env`.
Compose publishes Redis on `127.0.0.1:6379` only, so a server run on the host still reaches it at `redis://localhost:6379/1` while other machines on the network cannot.
Keep it that way: this Redis has no password, and the cache unpickles what it reads, so anyone who can write to it can run code in the app.

To build and run the image manually (without Compose), you must create a network and a Redis container, then connect the app to it:

```bash
docker build -t settledown .

docker network create settledown
docker run -d --name redis --network settledown redis:8
docker run -p 8000:8000 --network settledown --env-file .env -e REDIS_URL=redis://redis:6379/1 settledown
docker run -d --network settledown --env-file .env -e REDIS_URL=redis://redis:6379/1 --stop-timeout 330 settledown \
  uv run --no-sync celery -A settledown worker --concurrency 2
```

`docker run --env-file` keeps quotes as part of a value, so this recipe needs `.env` values written without quotes.
`--stop-timeout 330` is the worker's stop grace period, as in `docker-compose.yml`.

## API Reference

All endpoints are served under the `/api` prefix and require authentication. The API uses an HTTP Bearer scheme: the `GlobalAuth` class authenticates each request by comparing the supplied token against `settings.APP_AUTH`. Send the token in an `Authorization: Bearer <token>` header.

Interactive Swagger UI is available at **`/api/docs`** and the OpenAPI document at `/api/openapi.json`.
The same document is committed as [`openapi.json`](openapi.json), so every API contract change shows up in review.

### `POST /api/v1/receipts/receipt-items/`

Extract receipt items from an uploaded image using OCR via AI.

**Auth:** Bearer token required.

**Request** (`multipart/form-data`):

| Field | Type | Description |
| --- | --- | --- |
| `file` | File (UploadedFile) | Image file upload, at most `RECEIPT_IMAGE_MAX_BYTES` (20 MiB by default); a larger photo is refused with `413` before it is read, sent to the model or hosted |

**Response** (`200`):

| Field | Type | Description |
| --- | --- | --- |
| `receipt_items` | `list[OCRReceiptItemOut]` | Items in printed order, each with `english_name: str`, `japanese_name: str`, `item_order: int` (from 1), `cost: float`, `quantity: int` and `discount: float` |
| `en_shop_name` | `str` | Shop name in English |
| `jp_shop_name` | `str` | Shop name as printed |
| `tax_percentage` | `float` | The printed non-zero tax rate (the one with the largest taxable base when several are printed), or 0 |
| `total_amount` | `float` | What the group splits: the amount paid after every discount, coupon and points |
| `receipt_date` | `datetime` | The date printed on the receipt; without one, a background scan's `captured_at` (when the receipt's first photo was taken or chosen, which a retake keeps), or the request time for `POST /receipt-items/` |
| `receipt_image_url` | `str` | URL of the uploaded receipt image |

`cost` is what each line cost after its share of every discount, coupon, points and surcharge, so the items add up to `total_amount`.
In the example below, a 15% discount takes 300 off the 2,000 lotion, then 270 of redeemed points come off both lines in proportion (100 and 170).
When tax is added on top at one printed rate, `cost` stays before tax and the items plus `tax_percentage` add up to `total_amount`, as before.
`discount` is everything taken off the printed price, already subtracted from `cost`.
When a scan cannot be reconciled with the printed totals, or a discount's items cannot be settled from the printed numbers, nothing is allocated: every `cost` and `discount` is 0.
Printed prices are not returned as costs because they could add up to a misread total, which an app that checks costs against the total would accept.

The review fields describe the receipt as printed and how it was settled:

| Field | Type | Description |
| --- | --- | --- |
| `receipt_items[].list_price` | `float` | The price printed on the item's own line |
| `decimal_places` | `int` | Decimal places of the receipt's currency (0 for yen, 2 for cents) |
| `currency` | `str \| None` | The ISO 4217 code of the currency the receipt is printed in (`JPY`), or `null` when the scan could not tell or read something that is not an ISO 4217 currency; results stored before it was added read as `null`. Nothing converts it: the app uses it to start in a group with the same currency, and to warn when the chosen group's differs |
| `adjustments` | `list` | Every printed line that changed the amount to pay, in printed order: `printed_label`, `kind` (`discount`, `points` or `surcharge`), `amount`, `percentage`, `eligible_subtotal`, `item_orders`, `status` and `allocations` |
| `tax_lines` | `list` | The printed tax lines, one entry per printed line: `rate`, `taxable_amount`, `tax_amount`, each `null` when the line does not print it |
| `reconciliation` | `object` | `status` (`reconciled`, `needs_review` or `mismatch`) and the unexplained `difference` |

An adjustment's `status` is `verified` when printed numbers (a base amount or a percentage) prove which items it covers, `assumed` when it was taken from the receipt's layout or applied to the whole receipt, and `unresolved` when a person must choose its items.
`allocations` lists what each item took, and is empty unless the receipt reconciled.

Never add up every `tax_amount` in `tax_lines`.
A receipt that prints a line for each rate often prints their total as well, on a line with no rate (内消費税等), and that line is one more entry: beside entries with a `rate`, an entry without one is their total, not more tax.
The allocation reads them that way (`_reading` in `receipts/allocation.py`): whenever a rate is printed it counts only the lines that print one, and it adds every line up only when none does.
The app relies on that reading for the tax it shows: each rate's own tax when every rate prints it, and otherwise the tax printed without a rate.

**Example:**

```bash
curl -X POST "http://localhost:8000/api/v1/receipts/receipt-items/" \
  -H "Authorization: Bearer <APP_AUTH_TOKEN>" \
  -F "file=@receipt.jpg"
```

```json
{
  "receipt_items": [
    {
      "english_name": "Dry shampoo",
      "japanese_name": "ドライシャンプー",
      "item_order": 1,
      "cost": 900.0,
      "quantity": 1,
      "discount": 100.0
    },
    {
      "english_name": "Moisturizing lotion",
      "japanese_name": "保湿ローション",
      "item_order": 2,
      "cost": 1530.0,
      "quantity": 1,
      "discount": 470.0
    }
  ],
  "en_shop_name": "Sample Pharmacy",
  "jp_shop_name": "サンプル薬局",
  "tax_percentage": 10.0,
  "total_amount": 2430.0,
  "receipt_date": "2026-11-23T15:16:00",
  "receipt_image_url": "https://res.cloudinary.com/example/image/upload/receipt.jpg"
}
```

### `POST /api/v1/receipts/allocations/`

Recalculate a scanned receipt after a person chose which items each adjustment applies to.
The app's review step posts back what the scan returned, with each adjustment's `item_orders` set to the chosen items; fields it does not need are ignored.
There is no model call and no image: the same allocation runs with the chosen items, then reconciles against the same printed totals and tax lines.

**Auth:** Bearer token required.

**Request** (`application/json`):

| Field | Type | Description |
| --- | --- | --- |
| `decimal_places` | `int` | As the scan returned it |
| `receipt_items` | `list` | Each with `item_order` and `list_price` |
| `adjustments` | `list` | Each with `printed_label`, `kind`, `amount` and the chosen `item_orders`, plus `percentage` and `eligible_subtotal` as the scan returned them |
| `tax_lines` | `list` | The scan's `tax_lines` (optional) |
| `total_amount` | `float` | The scan's `total_amount` |

The chosen `item_orders` decide the allocation, and the printed `percentage` and `eligible_subtotal` check each choice: one they contradict comes back `assumed`, and when the per-rate tax bases then do not fit, those lines come back `unresolved` with `needs_review` rather than a `mismatch`.
Send them back as the scan returned them; leaving them out skips that check.

**Response** (`200`): `receipt_items` (each with `item_order`, `list_price`, `cost`, `discount`), `adjustments`, `reconciliation`, `tax_percentage` and `total_amount`, with the same meaning as in the scan response.
A choice that cannot be applied, such as an unknown item or a discount larger than what its items cost, is a `422` with a `detail` message.

### Background scans

The scan and push-token routes keep the bearer token and also require an `X-Installation-Id: <uuid>` header: the app installation that owns the scans and the push token.
A scan another installation owns is answered as if it did not exist.
A missing or malformed `X-Installation-Id` or `scan_id`, or a missing or invalid field, is a `422`; a body that cannot be parsed at all (malformed JSON or multipart) is a `400`.
Errors carry a `detail` message, and every `503` carries `Retry-After` (seconds).

Every scan answer is a `ScanOut`:

| Field | Type | Description |
| --- | --- | --- |
| `scan_id` | `uuid` | The scan's ID, generated by the app |
| `status` | `str` | `queued`, `processing`, `ready`, `needs_review`, `unreadable` or `failed` |
| `captured_at` | `str` | When the receipt's first photo was taken or chosen, exactly as the app sent it |
| `receipt` | `object \| null` | For `ready` (it reconciled) and `needs_review` (`reconciliation.status` is `needs_review` or `mismatch`), exactly what `POST /receipt-items/` returns; otherwise `null` |

`unreadable` means the model run ended without a usable transcription: retake the photo.
`failed` means a temporary problem (model provider, network, the photo host) outlasted the retries, the photo is gone from Cloudinary, or something unexpected went wrong: upload the photo again under a new scan ID.
A result stored before a deploy that this version cannot read (a backward-incompatible change to the receipt's shape) is also answered as `failed`, so the app uploads the photo again.

#### What the app relies on

The app (the `settle-down` repository) acts on these answers by itself, so a change to any of them needs a change there too:

- **The body of a refusal.**
  The app takes a `404`, `409` or `410` as this backend's word about a scan only when its body is `{"detail": "<a string>"}`, as every refusal of the scan routes is (`ErrorOut`).
  A host with no app behind it, an offline tunnel or a backend from before these routes can answer the same URL with those statuses, so one without that body is an error the app tries again: it never gives a photo a new scan ID, and never takes a delete off its list.
  A `DELETE` counts as done on `204`, or on a `404` or `410` with that body.
- **What a `Retry-After` holds back.**
  A `503` or `429` to `PUT /scans/{scan_id}` holds back the app's uploads alone; it goes on checking and deleting the scans the backend already has.
  One to `GET` or `DELETE /scans/{scan_id}` pauses all of them: uploads, status checks and deletes.
  So `GET` and `DELETE` answer `503` only when Redis cannot serve the scan store, never for a photo host problem: neither calls Cloudinary, and a destroy that cannot be queued is only logged.
  While it is open, the app sends a refused upload again as soon as its `Retry-After` is over, the whole photo each time: 30 seconds after each refusal while Cloudinary fails, 5 seconds after each while Redis or the broker does.
  It keeps a `Retry-After` between 1 second and 10 minutes, and waits 10 seconds when the header is missing.
- **A `413` is final.**
  The app keeps the photo as rejected, never sends it again, and asks for another one, from the camera or the photo library.
  It does so whoever answers `413`, and it reads nothing from the `detail`, so it words a photo that is too large and one the host cannot read as one state.
- **`captured_at` is the receipt's time, not the upload's.**
  A retake replaces the photo under a new scan ID and keeps the first photo's `captured_at`, and so does a new scan ID for the same photo (after a `404`, a `409`, a `410`, or a `failed` scan tried again).
  The push, the app's inbox and the date of a receipt that prints none then all name the same time.

#### `PUT /api/v1/receipts/scans/{scan_id}`

Upload a receipt photo to be scanned in the background (`multipart/form-data`).

| Field | Type | Description |
| --- | --- | --- |
| `file` | File | The photo, at most `RECEIPT_IMAGE_MAX_BYTES` |
| `captured_at` | `str` | When the receipt's first photo was taken or chosen, which a retake keeps: ISO 8601 with the phone's UTC offset in whole minutes, such as `2026-11-28T19:05:42.123+09:00` (at most 64 characters) |
| `captured_label` | `str` (optional) | The capture time as the phone shows it, such as `7:05 PM` or `19:05`, for the push (one line, at most 32 characters); a replay keeps the first one |

- `202`: accepted; the photo is hosted on Cloudinary and the scan finishes even if the app closes.
- `200`: this photo was already uploaded under this ID (same SHA-256), so this is a replay and the body is the scan's current state.
- `409`: a different photo was uploaded under this ID.
- `410`: the scan was deleted.
- `413`: the photo is larger than `RECEIPT_IMAGE_MAX_BYTES`, and refused before it is hosted or stored, or Cloudinary refused it (a `400`: over the plan's size limit, or not an image it can read), and nothing was stored.
  No upload of this photo can succeed: take another one.
- `503`: try again after `Retry-After`: Cloudinary did not take the photo for a reason that may pass (it could not be reached, a `5xx`, a rate limit, or the credentials; `Retry-After: 30`, since every retry sends the whole photo again), or Redis or the broker cannot be reached, or other requests kept changing the scan meanwhile (`Retry-After: 5`).
  Retry with the same photo and scan ID.

A replay, a conflict and a deleted scan are answered from Redis before anything is hosted.
A new scan waits for its photo's upload to Cloudinary: each try to connect waits up to 5 seconds (four tries, so an unreachable Cloudinary is a `503` in about 20 seconds), and each read up to `UPSTREAM_HTTP_TIMEOUT`.
The app's limit leaves the answer 60 seconds on top of the time to send the photo, which these values use up (see [Environment variables](#environment-variables)).

```bash
curl -X PUT "http://localhost:8000/api/v1/receipts/scans/0f8fad5b-d9cb-469f-a165-70867728950e" \
  -H "Authorization: Bearer <APP_AUTH_TOKEN>" \
  -H "X-Installation-Id: 8d1f2b8e-5f6a-4c47-9a39-0d6a3f0b7c11" \
  -F "file=@receipt.jpg" \
  -F "captured_at=2026-11-28T19:05:42.123+09:00" \
  -F "captured_label=7:05 PM"
```

```json
{
  "scan_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
  "status": "queued",
  "captured_at": "2026-11-28T19:05:42.123+09:00",
  "receipt": null
}
```

#### `GET /api/v1/receipts/scans/{scan_id}`

The scan's state: `200` with `ScanOut`, `404` when it is unknown, expired or lost in a Redis crash (upload the photo again under a new scan ID), `410` when it was deleted, and `503` with `Retry-After` when Redis cannot be reached or other requests kept changing the scan meanwhile.
A scan that is stuck (`queued` for `SCAN_REQUEUE_AFTER`, or `processing` past its deadline) is queued again first, so it may come back `queued`.

```json
{
  "scan_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
  "status": "ready",
  "captured_at": "2026-11-28T19:05:42.123+09:00",
  "receipt": {
    "receipt_items": [
      {
        "english_name": "Onigiri",
        "japanese_name": "おにぎり",
        "item_order": 1,
        "cost": 300.0,
        "quantity": 2,
        "discount": 0.0,
        "list_price": 300.0
      }
    ],
    "en_shop_name": "Sample Mart",
    "jp_shop_name": "サンプルマート",
    "tax_percentage": 10.0,
    "total_amount": 330.0,
    "receipt_date": "2026-11-28T19:04:00",
    "receipt_image_url": "https://res.cloudinary.com/example/image/upload/receipt.jpg",
    "decimal_places": 0,
    "currency": "JPY",
    "adjustments": [],
    "tax_lines": [{ "rate": 10.0, "taxable_amount": null, "tax_amount": 30.0 }],
    "reconciliation": { "status": "reconciled", "difference": 0.0 }
  }
}
```

A scan still going, or one that ended without a receipt, has `"receipt": null`, for example `{"scan_id": "...", "status": "unreadable", "captured_at": "...", "receipt": null}`.

#### `DELETE /api/v1/receipts/scans/{scan_id}`

Always `204` (or `503` with `Retry-After`).
It drops the result, suppresses the push, and leaves a tombstone for `SCAN_RESULT_TTL`, so the ID is refused with `410` from then on, even if the scan was unknown.
A worker still reading the scan discards what it finds.
The photo of a scan without a receipt (`queued`, `processing`, `unreadable` or `failed`) is destroyed on Cloudinary, unless Redis restarted since the scan was stored; a `ready` or `needs_review` scan's photo stays, since it is the receipt's image.

#### `PUT /api/v1/receipts/push-token`

Store the installation's Expo push token for 90 days, refreshed on every call: `204`, or `503` with `Retry-After`.
A token that is not `ExponentPushToken[...]` or `ExpoPushToken[...]` (at most 255 characters) is a `422`.

The app registers its token once per launch while notifications are allowed, and again after they are turned off and on.
A registration that fails (no answer, a `503`, any other error) is tried again by itself while the app is open, since no scan is pushed while the backend has no token: after 5 seconds, then twice as long each time up to 5 minutes, and at once when the phone is back online or the app comes back to the foreground.
After a `503` or `429` it sends nothing before the `Retry-After` is over, whatever else is due (between 1 second and 10 minutes, and 10 seconds without the header).

```json
{ "expo_push_token": "ExponentPushToken[xxxxxxxxxxxxxxxxxxxxxx]" }
```

#### `DELETE /api/v1/receipts/push-token`

Forget the installation's push token: `204`, or `503` with `Retry-After`.

#### The push notification

When a scan finishes, a separate task posts one message to `https://exp.host/--/api/v2/push/send`, with `Authorization: Bearer <EXPO_ACCESS_TOKEN>` when that is set.
That task runs from its own `push` queue, which the worker checks before the scans, so a push never waits behind the scans queued before it.
It is sent only if the scan still exists, has finished and was not deleted, so a scan the app has picked up and deleted gets no push.
A push sent before that delete arrived is still delivered, for a result the app has or is about to have.
With the app open that is common: the push is queued the moment the scan finishes, and the app's next status check, at most 10 seconds later, picks the result up.
The task claims the scan's push before sending it, for itself and until a deadline (the hard time limit plus a minute, as for a scan), and records the push once Expo has answered for good.
A duplicate message therefore sends nothing: it finds the push sent, or held by the first delivery, and then looks again at the deadline.
A claim that nobody ended (a worker child died while sending, or the worker could not reach Redis to learn that it held the push or to give it back) delays the push until that deadline, about six minutes, and does not lose it.
A whole worker that is killed while sending has its message handed out again only after the broker's visibility timeout, so that push goes out 15 to 17 minutes late (see [Flow 3](#flow-3---background-receipt-scans)).
Either push can arrive twice, when the worker that died had already sent it.

What the app does with a push, a late or a second one included:

- Open, it checks its scans at once; it also picks results up on launch and foreground, with or without a push.
- It hides the push (banner, sound and Notification Center entry) while that receipt is on screen, on its waiting screen or its details, and removes the one the phone showed meanwhile when the app comes back to the foreground with that receipt still on screen.
- A tap opens the receipt whose draft still waits on that scan, or the details it already saved for it.
  A scan no draft waits on any more (the receipt was submitted or discarded, or its photo was retaken or scanned again under a new scan ID) opens the inbox with "This receipt has already been submitted or discarded."
- Opening, submitting or discarding a receipt removes only the pushes of its own scan that the phone has shown by then, so a copy that arrives later still shows.
A `DeviceNotRegistered` ticket forgets the token; network errors, `429`, `5xx` and `MessageRateExceeded` are retried up to 3 times (after 30, 120 and 300 seconds), and waiting for a held push uses one of those retries.

```json
[
  {
    "to": "ExponentPushToken[xxxxxxxxxxxxxxxxxxxxxx]",
    "title": "Receipt ready",
    "body": "Your Sample Mart receipt is ready to split.",
    "data": {
      "type": "scan-result",
      "scanId": "0f8fad5b-d9cb-469f-a165-70867728950e",
      "status": "ready"
    },
    "sound": "default"
  }
]
```

| Outcome | Title | Body with a shop name | Body without one |
| --- | --- | --- | --- |
| `ready` | Receipt ready | Your {merchant} receipt is ready to split. | Your receipt from {time} is ready to split. |
| `needs_review` | Check the discounts | Your {merchant} receipt has discounts to confirm before splitting. | Your receipt from {time} has discounts to confirm before splitting. |
| `unreadable` | Couldn’t read receipt | Your receipt from {time} needs another photo. Tap to retake it. | (the same) |
| `failed` | Couldn’t finish scanning | Your receipt from {time} is still saved. Tap to try again. | (the same) |

`{merchant}` is `en_shop_name`, then `jp_shop_name`.
`{time}` is the `captured_label` the phone sent, so it follows the phone's 12- or 24-hour clock, and otherwise `captured_at` as HH:MM in its own UTC offset.
Both are the time of the receipt's first photo, a retake's too, so the push names the time the app's inbox lists that receipt under.
The body never repeats the title: it says which receipt, and what to do.

### `GET /api/v1/settle-up/groups/`

Retrieve the list of settle-up groups.

**Auth:** Bearer token required.

**Request** (query parameters):

| Parameter | Type | Description |
| --- | --- | --- |
| `limit` | `int` | Optional, at most this many entries (default `100`, at least `1`) |
| `offset` | `int` | Optional, entries to skip first (default `0`) |

**Response** (`200`): an object with `count`, the number of groups before `limit` and `offset`, and `items`, the groups newest first, each with:

| Field | Type | Description |
| --- | --- | --- |
| `name` | `str` | Group name |
| `id` | `str` | Group ID |
| `currency` | `str \| null` | The currency the group settles in (Settle Up `convertedToCurrency`) |

**Example:**

```bash
curl -X GET "http://localhost:8000/api/v1/settle-up/groups/" \
  -H "Authorization: Bearer <APP_AUTH_TOKEN>"
```

```json
{
  "items": [
    { "name": "Apartment", "id": "group-abc123", "currency": "JPY" },
    { "name": "Trip to Taipei", "id": "group-def456", "currency": "TWD" }
  ],
  "count": 2
}
```

### `GET /api/v1/settle-up/users/`

Retrieve the users in a specific settle-up group.

**Auth:** Bearer token required.

**Request** (query parameters):

| Parameter | Type | Description |
| --- | --- | --- |
| `group_id` | `str` | ID of the group (a Settle Up group key; one containing `.`, `/`, `#`, `$`, `[`, `]`, `?`, `%` or a control character is refused with `422`, since it would change the Firebase path) |
| `limit` | `int` | Optional, at most this many entries (default `100`, at least `1`) |
| `offset` | `int` | Optional, entries to skip first (default `0`) |

**Response** (`200`): an object with `count`, the number of active members before `limit` and `offset`, and `items`, the members, each with:

| Field | Type | Description |
| --- | --- | --- |
| `name` | `str` | User name |
| `id` | `str` | User ID |

**Example:**

```bash
curl -X GET "http://localhost:8000/api/v1/settle-up/users/?group_id=group-abc123" \
  -H "Authorization: Bearer <APP_AUTH_TOKEN>"
```

```json
{
  "items": [
    { "name": "Member 1", "id": "member-1" },
    { "name": "Member 2", "id": "member-2" }
  ],
  "count": 2
}
```

### `POST /api/v1/settle-up/transactions/`

Create a new settlement transaction. Transactions are filed in **the group's currency** (the group document's `convertedToCurrency`); amounts are assumed to already be denominated in it.

**Auth:** Bearer token required.

**Request** (`application/json`):

| Field | Type | Description |
| --- | --- | --- |
| `purpose` | `str` | Transaction purpose |
| `paying_member_id` | `str` | ID of the member paying |
| `tax_percentage` | `float` | Finite tax percentage, such as `8.25` or `10` |
| `total_amount` | `float` | Finite total transaction amount |
| `user_receipt_items` | `list[UserTransactionSchema]` | Receipt items per user (each with `member_id: str`, `cost: float`, finite and not negative) |
| `split_receipt_items` | `list[float]` | Optional split items, finite and not negative (defaults to an empty list) |
| `group_id` | `str` | Group ID (a Settle Up group key; one containing `.`, `/`, `#`, `$`, `[`, `]`, `?`, `%` or a control character is refused with `422`, since it would change the Firebase path) |
| `receipt_date` | `datetime \| None` | Optional receipt date; an offset is honoured and a date without one is read as UTC (defaults to now) |
| `receipt_image_url` | `str \| None` | Optional receipt image URL |

**Response:** `204 No Content` (empty body) when Settle Up filed the transaction.
The other answers carry a `detail` message:

- `422`: the body is invalid, or no member owes anything at cent precision, so there is nothing to split.
- `424`: Settle Up refused the transaction (for example an expired sign-in or a group the account no longer belongs to), so nothing was filed and it can be sent again.
- `502`: Settle Up failed while filing it, so it may or may not have been filed; check the group before sending it again.

**Example:**

```bash
curl -X POST "http://localhost:8000/api/v1/settle-up/transactions/" \
  -H "Authorization: Bearer <APP_AUTH_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{
    "purpose": "Sample Mart",
    "paying_member_id": "member-1",
    "tax_percentage": 10,
    "total_amount": 330.0,
    "user_receipt_items": [
      { "member_id": "member-1", "cost": 150.0 },
      { "member_id": "member-2", "cost": 150.0 }
    ],
    "split_receipt_items": [],
    "group_id": "group-abc123",
    "receipt_date": "2026-05-30T03:34:56.000Z",
    "receipt_image_url": "https://res.cloudinary.com/example/image/upload/receipt.jpg"
  }'
```

## Testing

Tests mock every external boundary (Firebase Auth, the Settle Up REST API via `requests`, the cache, the OCR agent, the image hosts, Expo's push API and the Celery broker), so **no live Redis or network access is required**.
The tests marked `redis` are the exception: they run the scan store's transactions against a real Redis (replays, tombstones, fencing, and what another call, an expiry, a lost reply or a stall does to them), and skip with the reason when none answers.
The shared test fixture group has exactly two members: **Member 1** and **Member 2**.

```bash
# Run the full test suite
uv run pytest

# With the coverage gate CI enforces (100% of lines and branches)
uv run pytest --cov

# Run a single test module
uv run pytest settle_up/tests/test_transaction.py

# A throwaway Redis for the tests marked redis (REDIS_TEST_URL defaults to
# redis://127.0.0.1:6380/15). It must be a server of their own: they flush their
# database before and after each test, and one may change the whole server for a moment
docker run -d --rm --name settledown-test-redis -p 127.0.0.1:6380:6379 redis:8
uv run pytest -m redis
REQUIRE_REDIS=1 uv run pytest --cov   # as CI runs it: a missing Redis fails instead of skipping
```

The suite is strict on purpose:

- **Warnings are errors** (`filterwarnings = ["error"]`), so a deprecation fails the PR that introduces it instead of the upgrade that removes the API.
- **HTTP tests go through the real stack**: each app's `tests/test_api.py` (and `settledown/tests/test_auth.py`) uses Django's test `Client`, so requests traverse the URL conf, middleware and bearer auth.
- **Live tests are opt-in.** Tests marked `live` call paid APIs and are deselected by default; run them with `uv run pytest -m live` (see `test_ocr_agent_live.py` for the keys and receipt image they need).
- **Redis tests use a Redis server of their own.** Tests marked `redis` use `REDIS_TEST_URL` (default `redis://127.0.0.1:6380/15`, a port the app never uses).
  They flush their database before and after each test, and the `refusing_writes` fixture makes the whole server refuse writes for a moment (with `min-replicas-to-write`, or as the replica of a master that is not there, each put back as it was found), which every client of every database on it feels, so a spare database on the app's Redis is not enough.
  They refuse database 0 and every database of a server the app's `REDIS_URL` or broker reaches, however the URL writes it (the servers are compared by identity, their `run_id`).
  That is all they can see, so share the test server with nothing else, and with no second test run at the same time.
  A test run killed while the server refuses writes leaves it refusing them: every redis test then fails with the two commands that put it back (`CONFIG SET min-replicas-to-write 0`, `REPLICAOF NO ONE`), until one of them or a restart does.
  Coverage reaches 100% without them, so a run without Redis still passes the gate.

### API contract snapshot

`openapi.json` must match what the code serves; a test fails when it is stale.
After an intentional API change, regenerate it and review the diff:

```bash
UPDATE_OPENAPI_SNAPSHOT=1 uv run pytest settledown/tests/test_openapi_schema.py
```

### Code quality checks

```bash
uv run black .              # format
uv run ruff check --fix .   # lint, including security (bandit) and Django rules
uv run mypy .               # type check with the django-stubs and pydantic plugins
uv run lint-imports         # architecture contracts (app layers and independence; money math stays pure)
uv run deptry .             # every import is a declared dependency, and vice versa
```

The rule sets and contracts live in `pyproject.toml`.
The import contracts keep the two apps independent of each other and of the `settledown` project package, layer each app as routes > services > integrations > pure logic, and forbid the money math (`receipts.allocation`, `settle_up.splitting`) from importing Django, ninja, HTTP clients or SDKs.

### Pre-commit hooks

A [pre-commit](https://pre-commit.com) config (`.pre-commit-config.yaml`) runs `black --check` and `ruff check` on the staged Python files before each commit.
The hooks shell out to `uv run`, so they reuse the versions pinned in the dev dependency group.
Install the git hook once per clone:

```bash
uv run pre-commit install
```

To run them against every tracked file, as the CI lint job does:

```bash
uv run pre-commit run --all-files
```

## Continuous integration

All workflows live in `.github/workflows/`.
Actions are pinned to exact version tags (for example `astral-sh/setup-uv@v10.3.3`) and container images to digests.
Every job gets read-only repository access unless it needs more.

| Workflow | Trigger | Jobs |
| --- | --- | --- |
| `ci.yml` | Every PR and push to `main` | **Lint** (ruff, actionlint), **Type check** (mypy), **Test** (pytest with the 100% coverage gate, with a `redis:8` service container and `REQUIRE_REDIS=1`), **Django checks** (`check`, `makemigrations --check`), and **CI passed**, which aggregates them all |
| `security.yml` | Every PR, push to `main`, and weekly | **pip-audit** over the hash-locked dependency set |
| `nightly.yml` | Daily | **Latest-dependencies canary**: `uv lock --upgrade`, then the tests (with the same Redis service and `REQUIRE_REDIS=1`, so the `redis` tests run on the newest redis-py, kombu and Celery) and mypy |

Make **CI passed** the required status check for `main` in the branch protection settings: it is green only when every CI job passed.

Both jobs run the `redis` tests on a `redis:8` service container with its default configuration, which nothing else uses, as those tests require.
The service is published on port 6380, never the app's default 6379, so the default `REDIS_URL` and broker stay unreachable in CI and a test that forgets to mock the cache or the broker fails there.

## Deployment

Production runs on Railway, from the one image this repository builds:

- **Web service:** the image's default command, Hypercorn.
- **Worker service:** the same image, started with `uv run --no-sync celery -A settledown worker --concurrency 2`, with the same variables as the web service.
  Leave out `-Q`: without it the worker consumes both of its queues, `push` and `celery`.
  Each prefork child runs one long-lived event loop for its scans.
  Set the service variable `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` to `330` on it (the service's draining time, `deploy.drainingSeconds` in config as code).
  When a new deployment replaces the worker, Railway sends the old one `SIGTERM`, and `SIGKILL` once the draining time is over, which is 0 seconds by default.
  Celery answers `SIGTERM` with a warm shutdown: it takes no more messages, waits for the scans being read, each of which ends within the hard time limit (300 s), and puts back the retries it holds for later.
  A worker killed before that leaves those scans `processing` and their messages unacknowledged, so each deploy leaves the scans it interrupts unread for 15 to 17 minutes, unless the app asks first (see [Flow 3](#flow-3---background-receipt-scans)).
  Docker Compose gives the worker the same time with `stop_grace_period`; raise both with the hard time limit.
- **Redis:** 6.2.5 or later (6.0.15 or later on the 6.0 line), with its default configuration.
  The scan store writes a scan only if it did not change or expire since it was read, and older releases apply a write to a scan that expired in between, which leaves a scan that never expires.
  Each change to a scan takes four or five round trips to Redis (a status check that changes nothing takes one), so Redis belongs close to both services.
  The broker uses database 2 of the same Redis unless `CELERY_BROKER_URL` says otherwise.
  Redis keeps each scan's state and its photo's Cloudinary URL and public ID, never the photo, so its memory stays small.
  A volume is recommended, so a restart keeps the scans in flight and the push tokens; nothing breaks without one, and a lost scan is uploaded again by the app (see [Flow 3](#flow-3---background-receipt-scans)).
- **Cloudinary:** background scans need working Cloudinary credentials on both services: the web service hosts each new scan's photo, and the worker destroys the photos that never become a receipt.
  Without them every background scan upload is a `503`.
- **Optional:** `EXPO_ACCESS_TOKEN`, when Expo push security is enabled.

The broker's visibility timeout (900 s) sits above the hard time limit (300 s) plus the longest retry countdown, so a message normally comes back that way only when its worker was killed without the time to stop.
It can still come back while its first delivery waits unacknowledged for a free worker child, for example when many retries fall due at once; the copy then finds the scan held by that delivery and looks again at the claim's deadline, and a push is claimed the same way before it is sent, so neither runs twice.

## Project Structure

```
settledown/
├── manage.py
├── pyproject.toml              # Dependencies and every tool's configuration
├── uv.lock
├── openapi.json                # Committed API contract (kept in sync by a test)
├── Dockerfile
├── docker-compose.yml
├── .github/workflows/           # ci.yml, security.yml, nightly.yml
├── settledown/                 # Django project: wiring only
│   ├── api.py                  # NinjaAPI, GlobalAuth, mounts each app's router, maps unparseable bodies to 400
│   ├── settings.py             # Settings (env vars, Redis cache, APP_AUTH, Celery, scans)
│   ├── celery.py               # The Celery app the scan worker runs (`celery -A settledown`)
│   ├── middleware.py           # Parses a PUT's form or multipart body when a route reads it
│   ├── urls.py                 # /api/ -> NinjaAPI
│   ├── asgi.py                 # ASGI entrypoint (settledown.asgi:application): Django, plus the lifespan protocol
│   └── tests/                  # Bearer auth, OpenAPI snapshot, entrypoints
├── receipts/                   # App: /api/v1/receipts/
│   ├── api.py                  # Router (routes only): /receipt-items/, /allocations/, /scans/{scan_id}, /push-token
│   ├── schemas.py              # Request/response schemas
│   ├── scan_jobs.py            # Background scans from the web side: upload, status, discard
│   ├── tasks.py                # Celery tasks: process_scan, notify_scan, destroy_photo
│   ├── services.py             # scan_receipt and scan_hosted_receipt (one read, allocation and response), recalculate_receipt
│   ├── scan_store.py           # Background scans and push tokens in Redis (transactions, fencing)
│   ├── scan_decisions.py       # Pure: what each scan store call answers and writes
│   ├── expo_push.py            # Sending a push through Expo's push API
│   ├── notifications.py        # Pure push copy for a finished scan
│   ├── ocr.py                  # Pydantic AI receipt agents (OpenRouter, OpenAI/LLM7), read_receipt
│   ├── image_hosting.py        # Photo hosting on Cloudinary (catbox.moe fallback for synchronous scans), download, destroy
│   ├── allocation.py           # Pure receipt money math: discount scope, allocation, reconciliation
│   ├── transcription.py        # ReceiptScan: what the OCR model transcribes
│   ├── llm7.py                 # LLM7ChatModel - LLM response parsing workaround
│   ├── models.py               # Empty - no application ORM models
│   └── tests/                  # Golden vectors, agent loop, routes over HTTP, scans on a real Redis
└── settle_up/                  # App: /api/v1/settle-up/
    ├── api.py                  # Router (routes only): groups, users, transactions
    ├── schemas.py              # Request/response schemas
    ├── services.py             # SettleUpClient: Settle Up REST calls, caching, transaction build
    ├── firebase_auth.py        # Firebase Auth REST sign-in
    ├── splitting.py            # Pure transaction-splitting math (tax inference, weights)
    ├── dto.py                  # Settle Up data structures
    ├── models.py               # Empty - no application ORM models
    └── tests/
        ├── conftest.py         # SettleUpClient with its external boundaries mocked
        └── test_*.py
```

## Notes & Limitations

- **No application database:** each app's `models.py` is empty; all state is external (Firebase, Redis, client).
- **No Django ORM models:** transactions are created only via the Firebase REST API.
- **No Django admin:** the app has no models to manage, and the admin answered requests without the API's bearer token.
- **Tax is all-or-nothing on transactions:** it is computed only if `member_items + member_taxes + shared_items + shared_taxes == total_amount` (float equality).
- **Scans with a deduction after tax do not reconcile**, nor do tax-on-top receipts at several rates whose printed bases do not identify each rate's items, nor receipts with a surcharge outside the tax base (such as a US gratuity with a printed tax rate); the app asks for review.
- **No FX conversion:** transactions are filed in the group's currency and receipt amounts are assumed to match it; a receipt in a different currency than its group is recorded unconverted.
- **The transaction endpoint trusts `total_amount`:** the scan endpoint reconciles every scan against the printed totals, but a transaction posted directly is not checked.
- **Settle Up metadata is cached ~24h** (~86,500s): group/member info may be stale until the cache expires.
- **Shared items are split evenly** across all active members; there are no per-member overrides.
- **A receipt image is required for a transaction** (the URL field is optional, but the OCR flow always provides it).
- **LLM errors raise `ModelRetry`;** a failed translation is logged and the model translates the text itself, so a blocked translator never fails a scan.
- **A Redis crash loses the scans in flight:** the app uploads them again at its next status check, with no push for them, and a scan can be pushed twice when Redis comes back from an older snapshot (see [Flow 3](#flow-3---background-receipt-scans)).
- **A Redis that refuses writes stops the worker:** the broker is the same Redis unless `CELERY_BROKER_URL` says otherwise, and Celery's Redis transport ends the worker when its read from the queue is refused (after a snapshot Redis could not save, or on a replica).
  The worker has to be restarted (`restart: always` in `docker-compose.yml` does it), and the messages it held come back once the visibility timeout (15 minutes) has passed, so their scans and pushes are late, not lost.
- **A push can be late or arrive twice:** when a worker child dies while sending one, or the worker cannot reach Redis around the send, the push goes out when its claim ends, about six minutes later; when the whole worker is killed, it goes out when the broker hands the message out again, 15 to 17 minutes later.
  It arrives a second time if the first had reached Expo (see [The push notification](#the-push-notification)).
- **Some photos that never became a receipt stay on Cloudinary:** one hosted by an upload that could not store its scan, one whose scan expired unfinished or was lost by Redis, one whose scan was stored before Redis last restarted, and one whose destroy task could not be queued or kept failing (see [Flow 3](#flow-3---background-receipt-scans)).
- **A background scan upload waits for Cloudinary:** a new scan is answered only once its photo is hosted, a Cloudinary outage makes every new upload a `503`, and a photo over the Cloudinary plan's size limit is a `413`, although it is under `RECEIPT_IMAGE_MAX_BYTES`, and only after it was sent to Cloudinary in full (see [Environment variables](#environment-variables)).
- **Push receipts are not checked**, since there are no periodic jobs: a push Expo accepted but could not deliver goes unnoticed, and the app still picks the result up on launch and foreground.

---

deploy v1
