# End-to-end test: Drive → Sidecar → Postiz → Bluesky

Low-setup channel smoke path. Bluesky uses an **app password** (no Meta OAuth).  
Postiz runs via `postiz-app/dev-setup.sh`; sidecar via `sidecar/run.sh` (do **not** pass `--with-sidecar` so the two stacks stay separate).

```text
Google Drive Inbox
  → sidecar ingest/process (AI captions)
  → Postiz Public API (upload + schedule)
    → Temporal bluesky queue
    → Bluesky network
```

## Preferred client demo (Postiz UI)

Primary path for demos: configure the brand and run sync entirely from Postiz Settings. Sidecar remains the automation backend; Swagger/OpenAPI is a fallback.

### Prerequisites

- Docker running
- Node 22 + pnpm (installed/checked by `dev-setup.sh`)
- Bluesky handle + **app password** ([bsky.app](https://bsky.app) → Settings → App Passwords)
- `sidecar/secrets/google.json` service account JSON
- Drive **Inbox** + **Processed** folders shared with that service account (Editor)
- AI key in `sidecar/.env` (`GEMINI_API_KEY` and/or `ANTHROPIC_API_KEY`)
- Matching service token in both stacks:
  - `sidecar/.env` → `SIDECAR_SERVICE_TOKEN=...`
  - `postiz-app/.env` → `SIDECAR_BASE_URL=http://127.0.0.1:8000/api/v1` and the same `SIDECAR_SERVICE_TOKEN`

### 1. Start Postiz (with Bluesky queue)

```bash
cd ~/social-media/postiz-app
./dev-setup.sh --all --all-queues
```

`--all-queues` is required so the orchestrator does **not** exclude `bluesky`.

Confirm:

| Component | URL |
|-----------|-----|
| UI | http://localhost:4200 |
| Public API | http://localhost:3000/public/v1 |
| Orchestrator | http://localhost:3002 |

1. Register / sign in at the UI.
2. Open **Settings → Agents** and copy the organization **Public API key** (sidecar still needs it for Postiz handoff).

### 2. Connect Bluesky in Postiz

1. Add channel → **Bluesky**.
2. Service: `https://bsky.social`
3. Identifier: your handle **without** `@`
4. Password: Bluesky **app password** (not your account password)
5. Save.

### 3. Start sidecar

Edit `~/social-media/sidecar/.env`:

```bash
POSTIZ_BASE_URL=http://host.docker.internal:3000/public/v1
POSTIZ_UI_URL=http://localhost:4200
POSTIZ_API_KEY=YOUR_POSTIZ_API_KEY
POSTIZ_ENABLED=true
SIDECAR_SERVICE_TOKEN=dev-sidecar-service-token-change-me
WORKER_INGEST_ENABLED=false
```

(`WORKER_INGEST_ENABLED=false` keeps the worker from emptying Inbox before you click Sync.)

```bash
cd ~/social-media/sidecar
./run.sh up
./run.sh logs api
```

Health:

```bash
curl -s http://127.0.0.1:8000/api/v1/health
curl -s http://127.0.0.1:8000/api/v1/ready
```

Ensure Postiz backend has the same token and can reach sidecar:

```bash
# postiz-app/.env
SIDECAR_BASE_URL="http://127.0.0.1:8000/api/v1"
SIDECAR_SERVICE_TOKEN="dev-sidecar-service-token-change-me"
```

Restart the Postiz backend after changing those vars.

### 4. Brand Automation wizard (Settings)

1. Open http://localhost:4200 → **Settings → Brand Automation** (`/settings?tab=brand_automation`).
2. Complete the wizard:
   - **Basics** — name, slug, timezone (`Africa/Nairobi` default)
   - **Caption guide** — required voice; optional hashtags / banned words / emoji / CTAs
   - **Automation** — demo default `auto_schedule`, or `approval_required`
   - **Drive** — Inbox + Processed folder IDs; share folders with the SA email shown
   - **Channel** — pick the connected Bluesky integration
   - **Run** — **Save brand**, drop **one image** (JPEG/PNG under **10 MB**) into Inbox, then **Sync now**
3. Expect sync response with `caption_bluesky` and `scheduled_for` ≈ now + 5 minutes.
4. Open the Postiz calendar — scheduled Bluesky post appears.

### Approval variant (same UI)

1. In the wizard, set automation to **Approval required** and save.
2. Drop an image → **Sync now** → asset stays pending.
3. The **Pending approvals** panel lists the asset; **Approve** schedules (~5 min), or **Reject** with a reason.

---

## Fallback: OpenAPI / curl

Use this if the Settings proxy is unavailable. Prefer the UI path above for client demos.

### Optional: Postiz-only API smoke (before sidecar)

```bash
curl -s http://localhost:3000/public/v1/integrations \
  -H "Authorization: YOUR_POSTIZ_API_KEY" | jq .
```

Upload a small image, then schedule via Public API as needed.

### Brand + channel via Swagger

Login:

```bash
TOKEN=$(curl -s http://127.0.0.1:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"YOUR_ADMIN_EMAIL","password":"YOUR_ADMIN_PASSWORD"}' | jq -r .access_token)
```

Or use `SIDECAR_SERVICE_TOKEN` as `Authorization: Bearer …` for machine calls.

Create/patch brand + map Bluesky (`PUT /brands/{id}/channels` with `{ "channels": [...] }`).

Dry-run in http://localhost:8000/docs:

1. Drop one image into Inbox.
2. **`POST /api/v1/drive/sync-now`**
3. Optional **`POST /api/v1/drive/publish-now`** for leftover `pending_approval`.
4. Approve via **`POST /api/v1/assets/{id}/approve`** when using approval mode.

### CLI run

```bash
curl -s -X POST "http://127.0.0.1:8000/api/v1/brands/BRAND_ID/run" \
  -H "Authorization: Bearer $TOKEN" | jq .
```

Watch worker:

```bash
cd ~/social-media/sidecar
./run.sh logs worker
```

---

## Failure checklist

| Symptom | Check |
|---------|--------|
| Settings Brand Automation 503 | `SIDECAR_BASE_URL` / `SIDECAR_SERVICE_TOKEN` on Postiz; sidecar up; restart backend |
| `/ready` postiz fail | `POSTIZ_API_KEY`, `POSTIZ_BASE_URL=http://host.docker.internal:3000/public/v1`, Postiz up |
| Channel map 400 | Migration `0003` applied; integration `identifier=bluesky` |
| Schedule created but never publishes | Restart Postiz with `--all-queues` |
| Caption validation fail | Bluesky text ≤300 chars; required brand hashtags present |
| Drive empty / ingest 0 | Folders shared to SA; not placeholder IDs |
| Rate limit / throttled | Wait; submit job retries |
| `platform` check constraint | Run Alembic upgrade / recreate API container |

## Ports cheat sheet

| Stack | Port |
|-------|------|
| Postiz UI | 4200 |
| Postiz backend / Public API | 3000 (`/public/v1`) |
| Postiz orchestrator | 3002 |
| Sidecar API | 8000 |
| Sidecar Postgres | 5433 |
