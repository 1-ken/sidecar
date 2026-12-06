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
