# Ubuntu Server & WSL2 Deployment Guide (`postiz-app` + `sidecar`)

Both repositories live side-by-side under `~/social-media/`:
- `~/social-media/postiz-app`
- `~/social-media/sidecar`

---

## Mode A — Native Node.js + Backing Docker Services (`dev-setup.sh`)

Matches the workflow from `dev-setup.ps1`, running Postgres/Redis/Temporal in Docker (`docker-compose.dev.yaml`) and Postiz (`backend :3000`, `orchestrator :3002`, `frontend :4200`) natively on Ubuntu Node.js 22 + `pnpm@10.6.1`:

```bash
cd ~/social-media/postiz-app

# Verify/install Linux Node 22 + pnpm 10.6.1 and fix .env paths without starting services:
./dev-setup.sh --check-only

# Local Ubuntu WSL development (backend + orchestrator w/ FB & IG queues + frontend + Sidecar):
./dev-setup.sh --all --with-sidecar

# Ubuntu VPS Production (builds frontend/backend/orchestrator & supervises via PM2):
./dev-setup.sh --install-apt-deps --prod --pm2 --with-sidecar
```

> In Mode A, Postiz's Public API is served directly by NestJS at `http://localhost:3000/public/v1` (or `http://host.docker.internal:3000/public/v1` from the Sidecar container, which `--with-sidecar` configures automatically).

---

## Mode B — Full Containerized Docker Compose (`deploy/stack.sh`)

Runs the prebuilt `ghcr.io/gitroomhq/postiz-app:latest` image (`:4007` → `:5000`) connected to `sidecar` over `postiz-shared-net` (`POSTIZ_BASE_URL=http://postiz:5000/api/public/v1`):

```bash
~/social-media/sidecar/deploy/stack.sh up
~/social-media/sidecar/deploy/stack.sh status
```

---

## Mode C — Microservices on Dokploy + Frontend on Vercel

Each service is its own Dokploy app with its own image; the Postiz Next.js frontend runs on Vercel; media lives in Cloudflare R2.

| Where | Service | Source | Public domain |
|---|---|---|---|
| Vercel | postiz frontend | `postiz-app`, root `apps/frontend` | `app.example.com` |
| Dokploy | `postiz-backend` | `postiz-app/apps/backend/Dockerfile` | `api.example.com` (port 3000) |
| Dokploy | `postiz-orchestrator` | `postiz-app/apps/orchestrator/Dockerfile` | none |
| Dokploy | `temporal` (Compose) | `postiz-app/docker-compose.temporal.yaml` | none |
| Dokploy | `sidecar-api` | `sidecar/Dockerfile`, `SIDECAR_ROLE=api` | `sidecar.example.com` (port 8000) |
| Dokploy | `sidecar-worker` | `sidecar/Dockerfile`, `SIDECAR_ROLE=worker` | none |
| Dokploy | `postiz-postgres`, `postiz-redis`, `sidecar-db` | Dokploy databases | none |

The auth cookie is set on the registrable domain of `FRONTEND_URL`, so the Vercel frontend and the Dokploy API **must** share a root domain (`app.example.com` + `api.example.com`). A `*.vercel.app` URL will not stay logged in.

### 1. Cloudflare R2

1. Create bucket `postiz-media`, attach a custom public domain (e.g. `media.example.com`).
2. Create an R2 API token (Object Read & Write) and note the account ID, access key, and secret.
3. Bucket CORS: allow origin `https://app.example.com`, methods `GET, PUT, POST, HEAD`, headers `*`.

### 2. Dokploy infrastructure (one project, e.g. `social`)

All Dokploy services join `dokploy-network`; they reach each other by **App Name**. When creating each service, set the App Name exactly as below (or substitute the generated name in the env files).

1. Databases: `postiz-postgres` (Postgres 17), `postiz-redis` (Redis 7), `sidecar-db` (Postgres 16). Do not expose them externally.
2. Temporal: Create > Compose > Git `1-ken/postiz-app`, compose path `./docker-compose.temporal.yaml`, env `TEMPORAL_DB_PASSWORD=<random>`. Deploy. It joins `dokploy-network` with alias `temporal` (`temporal:7233`) and auto-creates the `default` namespace. To use the UI, add `COMPOSE_PROFILES=ui` and a domain with basic auth on `temporal-ui:8080`.

### 3. Dokploy applications

For every app: Source = GitHub, branch `main`, Build Type = Dockerfile, Auto Deploy on.

| App | Repo | Dockerfile path | Build context | Watch paths | Env |
|---|---|---|---|---|---|
| `postiz-backend` | `postiz-app` | `apps/backend/Dockerfile` | `.` | `apps/backend/**`, `libraries/**`, `package.json`, `pnpm-lock.yaml` | `postiz-app/deploy/dokploy/postiz.env.example` |
| `postiz-orchestrator` | `postiz-app` | `apps/orchestrator/Dockerfile` | `.` | `apps/orchestrator/**`, `libraries/**`, `package.json`, `pnpm-lock.yaml` | same file |
| `sidecar-api` | `sidecar` | `Dockerfile` | `.` | `app/**`, `alembic/**`, `pyproject.toml`, `uv.lock`, `Dockerfile` | `sidecar/deploy/dokploy/sidecar.env.example`, `SIDECAR_ROLE=api` |
| `sidecar-worker` | `sidecar` | `Dockerfile` | `.` | same as api | same file, `SIDECAR_ROLE=worker` |

- `postiz-backend` runs `prisma db push` before start (`RUN_DB_PUSH=true`); `sidecar-api` runs `alembic upgrade head` before start (`RUN_MIGRATIONS=true`).
- Sidecar Google credentials: Advanced > Mounts > File Mount, path `/run/secrets/google.json`, paste the service-account JSON (on both sidecar apps). Secrets are never baked into the image.
- Domains (Let's Encrypt): `api.example.com` → `postiz-backend:3000`, `sidecar.example.com` → `sidecar-api:8000`.
- Build the Postiz images on a host with at least 8 GB RAM (or build in CI and point Dokploy at a registry image).
- Deploy order: databases → temporal → `postiz-backend` → `postiz-orchestrator` → `sidecar-api` → `sidecar-worker`.

### 4. Vercel frontend

1. Import `1-ken/postiz-app`, Root Directory `apps/frontend`, enable "Include source files outside of the Root Directory". Node.js 22.x.
2. `apps/frontend/vercel.json` sets the monorepo install/build commands and skips builds when only backend/orchestrator/extension changed.
3. Env vars: `postiz-app/deploy/dokploy/frontend.vercel.env.example`.
4. Add custom domain `app.example.com`.

### 5. Cutover checks

1. Register/log in on `https://app.example.com`; the `auth` cookie domain should be `.example.com`.
2. Upload an image; it should be served from the R2 domain.
3. Connect Bluesky, schedule a post a few minutes out, and confirm a workflow run in Temporal and the post publishing (orchestrator logs).
4. Generate a Postiz API key, set `POSTIZ_API_KEY` on both sidecar apps, redeploy, then `curl https://sidecar.example.com/api/v1/ready` → `{"status":"ready",...}`.
5. Run the sidecar flow from [`docs/e2e-bluesky.md`](../docs/e2e-bluesky.md) (`POST /brands/{id}/run`).
6. Update every social provider's OAuth redirect URI to `https://app.example.com/integrations/social/<provider>`.

---

## Sidecar automation smoke (after stack is up)

1. In Postiz UI, connect test Facebook Page + Instagram; copy integration IDs.
2. Sidecar: create/update brand with `automation_mode`, `daily_run_time` (HH:MM), `timezone`, Drive folders shared to the service account, and `PUT /brands/{id}/channels`.
3. `auto_schedule`: drop an image in Inbox before/at `daily_run_time` (or `POST /brands/{id}/run`) → confirm scheduled post on Postiz calendar.
4. `approval_required`: same drop → asset stays `pending_approval` until approve → then Postiz schedule.

### Bluesky (low-setup) E2E

Prefer Bluesky for local smoke (app password, no Meta OAuth). Full copy-paste guide:

→ [`docs/e2e-bluesky.md`](../docs/e2e-bluesky.md)

Summary: `./dev-setup.sh --all --all-queues` in `postiz-app`, then `./run.sh up` in `sidecar` (not `--with-sidecar`), map `platform: bluesky`, drop an image, `POST /brands/{id}/run`.

---

## Public HTTPS Reverse Proxy on Ubuntu VPS (Caddy)

Meta OAuth callbacks and Instagram Graph API media URL fetches require public HTTPS:

1. Point DNS for `postiz.yourdomain.com` and `sidecar.yourdomain.com` to your Ubuntu VPS.
2. In `~/social-media/postiz-app/.env`, set `MAIN_URL`, `FRONTEND_URL`, and `NEXT_PUBLIC_BACKEND_URL` to your `https://` URLs.
3. Copy `~/social-media/sidecar/deploy/Caddyfile.example` to `/etc/caddy/Caddyfile` (proxying to `:4200`/`:3000` in Mode A or `:4007` in Mode B) and run `sudo systemctl reload caddy`.
