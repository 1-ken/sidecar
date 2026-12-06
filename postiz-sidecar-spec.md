# Sidecar Spec: Drive → Claude Captions → Approval → Postiz (FastAPI)

Single source of truth for the backend agent. Build exactly what is described. Items marked **verify** must be checked against the current official docs before coding (Postiz, Meta, Google, Anthropic change often). Do not invent API fields.

---

## 1. Goal

A small FastAPI service plus worker that sits **beside a self-hosted Postiz instance**. Postiz handles social accounts (OAuth), scheduling, publishing and analytics. This service handles the parts Postiz does not:

**Google Drive → analyze media → generate brand-guided captions → human approval → hand off to Postiz**

```
Google Drive (per-brand Inbox folder)
        │ poll
        ▼
  Worker ──► Claude (analyze + caption, brand guide)
        │
        ▼
  Postgres (sidecar DB)  ◄──── FastAPI ◄──── approval UI / notifier
        │
        ▼
  Postiz Public API  ──►  Facebook Page + Instagram
```

### In scope (MVP)
- Channels: Facebook Page and Instagram, connected inside Postiz.
- Images first, then video.
- Multi-brand data model from day one (one Drive folder + guide + Postiz channels per brand).
- Approval before anything is scheduled or published.

### Out of scope (later phases)
- Metrics dashboard (use Postiz analytics first; later pull `GET /analytics/...` for the caption feedback loop).
- Comment webhooks and the reply agent (the design must not block adding them).
- X, TikTok, WhatsApp.
- Own frontend (MVP approval happens in Postiz drafts and/or a notifier; see §8).

---

## 2. What Postiz does vs what this service does

| Postiz (do not rebuild) | Sidecar (build) |
|---|---|
| Connect FB/IG accounts via OAuth | Drive watching and ingest |
| Calendar, scheduling, publishing | Media analysis (Claude vision, ffmpeg frames) |
| Media library and uploads | Caption generation with brand guide |
| Post analytics | Approval workflow and notifications |
| Team UI | Per-brand config, audit log, retries |

The service talks to Postiz **only through its public REST API**. Do not modify Postiz code and do not touch its database.

---

## 3. Tech stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 |
| Framework | FastAPI (async), Uvicorn |
| Validation / settings | Pydantic v2, `pydantic-settings` |
| ORM / DB | SQLAlchemy 2.0 async, `psycopg[binary]` v3, PostgreSQL 16 (own database, separate from Postiz) |
| Migrations | Alembic (never `create_all` outside tests) |
| HTTP | `httpx.AsyncClient`, timeouts always set |
| Retries | `tenacity` |
| AI | `google-genai` (default) and `anthropic` SDKs behind `MediaAnalyzer` / `CaptionWriter` interfaces, model names from env |
| Drive | `google-api-python-client` + `google-auth` (sync; wrap with `asyncio.to_thread`) |
| Scheduling | `APScheduler` in a separate worker process |
| Auth | Single admin: JWT (`pyjwt`) + `argon2-cffi`; or a static API key for MVP |
| Logging | `structlog` or JSON stdlib logging |
| Tests | `pytest`, `pytest-asyncio`, `respx` |
| Quality | `ruff`, `mypy --strict`, `pre-commit` |
| Packaging | `uv`, pinned lockfile |
| Video frames | `ffmpeg` via `asyncio.create_subprocess_exec` |

No separate storage bucket: Postiz accepts media uploads (see §7.3), so the service uploads files straight to Postiz.

---

## 4. Project structure

```
sidecar/
├── pyproject.toml
├── Dockerfile
├── alembic.ini
├── alembic/versions/
├── .env.example
├── app/
│   ├── main.py                  # app factory, lifespan
│   ├── core/
│   │   ├── config.py            # Settings, cached get_settings()
│   │   ├── db.py                # async engine, session dependency
│   │   ├── security.py          # JWT, hashing
│   │   ├── logging.py           # JSON logs, request-id middleware
│   │   ├── errors.py            # domain exceptions + handlers
│   │   └── deps.py
│   ├── auth/
│   ├── brands/                  # router, schemas, models, service
│   ├── assets/                  # ingested media + captions + state machine
│   ├── approvals/               # approve/reject logic, notifier interface
│   ├── integrations/
│   │   ├── drive.py
│   │   ├── claude.py            # analyze + caption
│   │   ├── media.py             # ffmpeg frame extraction
│   │   └── postiz.py            # Postiz public API client
│   └── worker/
│       ├── main.py              # python -m app.worker.main
│       └── jobs/                # ingest.py, process.py, submit.py, sync.py
└── tests/ (unit/, integration/)
```

Rules: routers hold no business logic; services take an `AsyncSession` and plain arguments; integrations have no DB access; Pydantic schemas are separate from ORM models.

---

## 5. Configuration (`.env.example`)

```
APP_ENV=dev                       # dev | test | prod
LOG_LEVEL=INFO
API_PREFIX=/api/v1
CORS_ORIGINS=http://localhost:3001

DATABASE_URL=postgresql+psycopg://app:changeme@sidecar-db:5432/sidecar

JWT_SECRET=<long-random>
ACCESS_TOKEN_MINUTES=60
ADMIN_EMAIL=you@example.com
ADMIN_PASSWORD=<set-on-first-run>

ANALYZER_PROVIDER=gemini          # gemini | claude
CAPTION_PROVIDER=gemini           # gemini | claude

GEMINI_API_KEY=                   # required when analyzer or caption provider is gemini
GEMINI_MODEL=gemini-3.5-flash-lite  # verify current model string in Google docs

ANTHROPIC_API_KEY=                # required when analyzer or caption provider is claude
CLAUDE_MODEL=claude-sonnet-5-5    # verify current model string

GOOGLE_CREDENTIALS_FILE=/run/secrets/google.json
DRIVE_POLL_SECONDS=60

# Postiz (self-hosted)
POSTIZ_BASE_URL=http://host.docker.internal:5000/api/public/v1   # verify port and path for your instance
POSTIZ_API_KEY=                   # from Postiz Settings; sent raw in the Authorization header
POSTIZ_CREATE_POST_MAX_PER_HOUR=30  # match your instance's configured limit

# Approval
APPROVAL_MODE=postiz_draft        # postiz_draft | sidecar
NOTIFY_CHANNEL=email              # email | telegram | slack (pluggable)
```

Fail fast at startup if a required variable is missing.

---

## 6. Data model

UUID primary keys, `created_at` / `updated_at` (timestamptz, UTC), indexes on all FKs and status columns.

**users**: id, email (unique), password_hash, is_active.

**brands**: id, name, slug (unique), `guide` (JSONB, validated by a Pydantic model), drive_inbox_folder_id, drive_processed_folder_id, is_active, `automation_mode` (`approval_required` | `auto_schedule` | `postiz_draft`), `daily_run_time` (HH:MM or null for continuous poll), `timezone` (IANA), `last_run_at` (timestamptz, last daily/manual ingest).

```json
{
  "voice": "friendly, concise, Kenyan English with light Sheng",
  "banned_words": ["cheap", "guaranteed"],
  "hashtags": {"always": ["#BrandName"], "pool": ["#Nairobi", "#Kenya"]},
  "emoji_rules": "max 2 per caption, never in the first line",
  "cta_patterns": ["DM us to order", "Link in bio"],
  "examples": [{"platform": "instagram", "caption": "..."}]
}
```

**brand_channels**: id, brand_id, platform (`facebook` | `instagram` | `bluesky`), postiz_integration_id (from `GET /integrations`), is_active. Unique on (brand_id, platform). Up to 3 channels per brand.

**assets**: id, brand_id, drive_file_id (unique per brand), filename, mime_type, media_type (`image` | `video`), intent (JSONB: campaign, CTA, target date parsed from filename), `analysis` (text), `postiz_media` (JSONB: id + path returned by upload), `status`, `error`, approved_by, approved_at.

**captions**: id, asset_id, platform, text, version (int), status (`draft` | `approved` | `submitted` | `failed`), postiz_post_id, scheduled_for (nullable), attempts (int), error. Unique on (asset_id, platform, version).

**job_events**: id, kind, ref_id, level, message, payload (JSONB).

### Status state machine (assets)

```
ingested → analyzing → captioning → pending_approval → approved → submitted
                                          │                          │
                                          └──→ rejected              └──→ failed (retryable)
```

- Transitions live in one module (`assets/state.py`); illegal transitions raise a domain error.
- Every job is **idempotent**: re-running must not duplicate Claude calls, Postiz uploads or posts.

---

## 7. Integrations

### 7.1 Google Drive
- Service account, with each brand's Inbox folder shared to it.
- `list_new_files(folder_id)`: images and videos not yet in `assets.drive_file_id`.
- Stream downloads to a temp file (never whole videos in memory).
- On success, move the file to the brand's Processed folder.
- Optional intent from filename: `campaign__cta__YYYY-MM-DD__name.jpg` → `assets.intent`.
- Sanitize filenames.

### 7.2 AI Providers (`MediaAnalyzer` & `CaptionWriter`)
Two small provider-agnostic interfaces (`integrations/ai.py`) with factory selection via `ANALYZER_PROVIDER` and `CAPTION_PROVIDER` (`gemini | claude`):

1. **Analyze (`MediaAnalyzer`)**:
   - **Gemini (`integrations/gemini.py`, default)**:
     - Images `<= 20 MB`: sent inline (`types.Part.from_bytes`).
     - Videos (any size) or files `> 20 MB`: upload via the Gemini File API, poll until state is `ACTIVE`, run the analysis prompt, and delete the uploaded file on completion.
     - Processes both audio and visual streams natively — **no `ffmpeg` frame extraction** on the Gemini path.
     - Returns a structured summary covering: content, mood, product/setting, spoken words, on-screen text, and language.
   - **Claude (`integrations/claude.py`)**:
     - Image (or 4–6 `ffmpeg` keyframes for video) → text summary: content, mood, products, visible text, language.
2. **Caption (`CaptionWriter`)**:
   - Analysis + `brand.guide` + intent → structured output `{caption_facebook, caption_instagram}` validated by a Pydantic model (`GeneratedCaptionsPayload`); never parse free text.
   - Supported by both Gemini (`response_mime_type="application/json"` + `response_schema`) and Claude (tool use / constrained decoding with cacheable system block).

Both calls use timeouts and retry on 429/5xx. Post-generation checks in code are identical regardless of provider: no banned words, within platform length limits, non-empty, required hashtags present. On failure, regenerate up to 2 times, then mark `failed`. Log provider and token usage.

### 7.3 Postiz client (`integrations/postiz.py`)
Base URL from `POSTIZ_BASE_URL`. Auth: header `Authorization: <api key>` (raw value, no `Bearer`). **Verify every field below against the Postiz public API docs / OpenAPI before use.**

| Need | Endpoint |
|---|---|
| List connected channels (the API calls them "integrations") | `GET /integrations` |
| Upload media file | `POST /upload` (multipart, field `file`) |
| Upload from URL | `POST /upload-from-url` (`{"url": ...}`) |
| Create post | `POST /posts` with top-level `type`: `now`, `schedule` or `draft` |
| List / delete posts | `GET /posts`, `DELETE /posts/...` |
| Analytics (later phase) | `GET /analytics/post/{postId}` |

Notes:
- The upload response returns a media object (id and path) that is referenced in the post's images/media when creating a post.
- Each platform has its own **provider settings schema** (discriminated by a `__type` field). Read the Facebook and Instagram provider pages and model them as Pydantic types.
- **Rate limit**: the docs state 30 requests per hour on the create-post endpoint (cloud; on self-hosted it is configurable). Add a token bucket in the client, honour `429`, and surface "throttled" in `job_events`.
- Wrap in a typed client: `PostizAuthError`, `PostizRateLimitError`, `PostizTransientError`, `PostizPermanentError`. Retry only transient errors.
- A timeout on create-post is **ambiguous**: before retrying, check `GET /posts` for the content in the expected window to avoid double posting.

---

## 8. Approval / automation design

Per-brand `Brand.automation_mode` (not the global env) controls handoff after captions. Global `APPROVAL_MODE` is only the **default for new brands** (`postiz_draft` → `postiz_draft`, `sidecar` → `approval_required`).

**`postiz_draft`**
1. After captions pass checks, create one Postiz post per platform with `type: "draft"`.
2. Notify the team ("New draft for {brand}: {filename}") with a link to Postiz.
3. A human edits, schedules or deletes the draft in Postiz.
4. Asset status becomes `submitted`; the sync job later records outcomes.

**`approval_required`**
1. Asset sits in `pending_approval`; the notifier sends captions with Approve / Reject links (signed, single-use, expiring).
2. `POST /assets/{id}/approve` (optionally with edited captions and a `scheduled_for`) enqueues submission.
3. If `scheduled_for` is omitted, resolve via filename intent → AI `suggested_post_time` + Postiz `GET /find-slot/:id` → fallback.
4. The submit job creates the Postiz post with `type: "schedule"` (or `now`).

**`auto_schedule`**
1. Skip human gate: captions + asset become `approved`.
2. Resolve publish time (filename intent → AI suggestion reconciled with `GET /find-slot/:id` → fallback).
3. Submit immediately via Postiz `type: "schedule"` (reuse uploaded `postiz_media`; never double-upload).

**Daily Drive pickup:** brands with `daily_run_time` (HH:MM in `timezone`) ingest once per brand-local day after that time; `daily_run_time=null` keeps continuous polling. `POST /brands/{id}/run` forces ingest and counts as today's run.

The `Notifier` is an interface (`send(brand, asset, captions, links)`) with email first; Telegram, Slack and WhatsApp can follow without touching the workflow.

---

## 9. API surface

Base `/api/v1`. All routes except `/health`, `/ready`, `/auth/login` and signed approval links require auth.

| Method | Path | Purpose |
|---|---|---|
| GET | `/health`, `/ready` | Liveness / readiness (DB + Postiz reachable) |
| POST | `/auth/login` | Credentials → JWT |
| GET, POST | `/brands` | List / create (incl. automation_mode, daily_run_time, timezone) |
| GET, PATCH | `/brands/{id}` | Read / update (incl. guide + automation settings) |
| POST | `/brands/{id}/run` | Force Drive ingest + process for one brand |
| GET | `/brands/{id}/postiz-channels` | Proxy `GET /integrations` to help map channels |
| PUT | `/brands/{id}/channels` | Map platform → postiz_integration_id |
| GET | `/assets` | List; filters `brand_id`, `status`; paginated |
| GET | `/assets/{id}` | Detail with captions and events |
| PATCH | `/assets/{id}/captions/{platform}` | Edit caption (only while `pending_approval`) |
| POST | `/assets/{id}/approve` | Approve (sidecar mode) → 202 |
| POST | `/assets/{id}/reject` | Reject with reason |
| POST | `/assets/{id}/regenerate` | Re-run captioning → 202 |
| POST | `/assets/{id}/retry` | Retry failed step → 202 |
| POST | `/ingest/run` | Trigger an ingest cycle manually (admin) |
| GET | `/events` | Recent job events |

Conventions: `response_model` and explicit status codes on every route; one error shape `{"error": {"code","message","details"}}`; paginate every list (default 20, max 100); `Annotated[..., Depends(...)]`; `202 Accepted` for actions that enqueue work.

---

## 10. Worker jobs

Separate process (same image, different command).

| Job | Schedule | Behaviour |
|---|---|---|
| `ingest` | every `DRIVE_POLL_SECONDS` | Per active brand: list new Drive files → download → insert `assets` (`ingested`) |
| `process` | every 30 s | Claim `ingested` → analyze → caption → validate → upload media to Postiz → create captions → `pending_approval` (or create Postiz drafts in `postiz_draft` mode) |
| `submit` | every 30 s | Claim `approved` (sidecar mode) → create Postiz posts → record `postiz_post_id` → `submitted` |
| `sync` | every 15 min | For `submitted` captions, `GET /posts` and record published/failed state; write `job_events` |

Claim work with `SELECT ... FOR UPDATE SKIP LOCKED`, set an in-progress status, commit. This makes multiple workers safe with no Redis. Retries: transient errors up to 3 attempts with backoff, then `failed` with a readable `error`.

---

## 11. FastAPI best-practice checklist

**Design**
- App factory in `main.py`, `lifespan` for startup/shutdown (not `on_event`).
- Dependency injection for session, settings, current user.
- Versioned prefix; thin routers; services hold logic.

**Async correctness**
- No blocking calls in `async def`: wrap Drive client with `asyncio.to_thread`; ffmpeg via `create_subprocess_exec`, never `shell=True`.
- One shared `httpx.AsyncClient` per integration, created in lifespan, with connect/read timeouts.

**Data**
- SQLAlchemy 2.0 style, `expire_on_commit=False`.
- Schema changes only via Alembic; constraints in the DB.

**Security**
- argon2 password hashing, JWT with expiry, constant-time secret comparison.
- Postiz API key and Anthropic key only in env; never logged or returned.
- CORS restricted; disable `/docs` and `/redoc` when `APP_ENV=prod`.
- Cap upload sizes and allowed MIME types. Rate-limit `/auth/login`.

**Reliability**
- Request-ID middleware, structured JSON logs.
- Idempotent jobs; graceful shutdown releases claimed rows.

**Quality**
- Type hints everywhere; `ruff` and `mypy --strict` pass in CI.
- Unit tests: state machine, caption validation, filename intent parsing, Postiz client error mapping. Integration tests against real Postgres with external APIs mocked via `respx`. 80%+ coverage on `services/` and `integrations/`.

---

## 12. Local development (Windows 11)

- Keep the repo inside WSL (`~/sidecar`), not under `/mnt/c`.
- Docker Desktop with WSL2 backend and WSL integration enabled.
- `.gitattributes`: `* text=auto eol=lf`.
- Run **Postiz from its official Docker quick start** as a separate compose project and note its host port. The sidecar reaches it at `POSTIZ_BASE_URL`; on Docker Desktop use `host.docker.internal`.
- Connect your **test** Facebook Page and Instagram account inside Postiz first. Self-hosted Postiz needs your own Meta app credentials and any required review; follow Postiz's provider docs (**verify**).

`Dockerfile`:

```dockerfile
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /code
COPY pyproject.toml uv.lock ./
RUN pip install uv && uv sync --frozen --no-dev
COPY . .
RUN useradd -m app && chown -R app /code
USER app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

Compose services: `sidecar-db` (Postgres 16 with healthcheck), `api` (`depends_on: condition: service_healthy`, runs `alembic upgrade head` first), `worker` (`python -m app.worker.main`). Provide a `Makefile` with `up`, `down`, `migrate`, `revision m="..."`, `test`, `lint`, `fmt`, `seed` (admin user + sample brand).

---

## 13. Milestones and acceptance criteria

**M1: Skeleton**: `docker compose up` starts DB, API and worker; `/health` and `/ready` return 200 (ready checks Postiz reachability); initial migration applied; admin login works; CI runs ruff, mypy, pytest.

**M2: Brands and channels**: brand CRUD with validated guide; `/brands/{id}/postiz-channels` lists Postiz channels; mapping saved.

**M3: Ingest + analysis**: an image dropped in a brand's Inbox becomes an `assets` row with an analysis; file moved to Processed; re-running creates no duplicates.

**M4: Captions**: FB and IG captions generated, passing banned-word, length and hashtag checks; regeneration works; Claude usage logged.

**M5: Postiz handoff**: media uploaded to Postiz; in `postiz_draft` mode a draft appears in Postiz for each platform on the **test** channels; notification sent.

**M6: Sidecar approval (phase 2)**: approve/reject/edit via API and signed links; approved assets are scheduled in Postiz; failures end in `failed` with a readable error and working `/retry`; ambiguous timeouts never double-post.

**M7: Sync + video**: sync job records outcomes; ffmpeg frame extraction feeds analysis; a video publishes end to end through Postiz.

**M8: Per-brand automation**: `automation_mode` + `daily_run_time`/`timezone`/`last_run_at` on brands; `POST /brands/{id}/run`; `auto_schedule` uses Postiz `find-slot` + AI `suggested_post_time`; process branches on brand mode (not global env).

---

### Live smoke checklist (M8)

1. Map Postiz FB/IG channels on a brand; set `automation_mode=auto_schedule` and `daily_run_time` ~1 minute ahead (brand TZ).
2. Drop an image in the Drive Inbox; watch worker: ingest → analyze → caption → find-slot → `POST /posts` `type=schedule`.
3. Confirm the post on the Postiz calendar UI.
4. Second brand with `approval_required`: captions stop at `pending_approval` until approve.

---

## 14. Agent working rules

- Build milestone by milestone; do not start the next until acceptance criteria pass.
- Never call real Drive, Claude or Postiz APIs in automated tests.
- No dependencies beyond §3 without a stated reason.
- When unsure about Postiz, Meta, Google or Anthropic behaviour, read the official docs and cite the page in a code comment.
- Small commits, one concern each; migrations committed with the model change.
- Ask before changing the data model, state machine or public API.

---

## 15. Open questions for the owner

1. One brand or several at launch?
2. Approval: is editing and scheduling drafts inside Postiz enough for MVP, or do you want approval buttons in email, Telegram, Slack or WhatsApp?
3. Which notification channel first?
4. Are a test Facebook Page and Instagram account already connected in Postiz?
