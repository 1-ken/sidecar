# Ubuntu Server Deployment Guide (`postiz-app` + `sidecar`)

## 1. Sync Both Repositories to Ubuntu Server
```bash
rsync -avz --exclude node_modules --exclude .venv ~/postiz-app ubuntu@your-server:~/postiz-app
rsync -avz --exclude .venv --exclude .pytest_cache ~/sidecar ubuntu@your-server:~/sidecar
```

## 2. Configure Production `.env` Files
1. In `~/postiz-app/.env`: set `MAIN_URL`, `FRONTEND_URL`, and `NEXT_PUBLIC_BACKEND_URL` to `https://postiz.yourdomain.com`.
2. In `~/sidecar/.env`:
   - `APP_ENV=prod`
   - `POSTIZ_BASE_URL=http://postiz:5000/api/public/v1`
   - `POSTIZ_UI_URL=https://postiz.yourdomain.com`
   - `APP_BASE_URL=https://sidecar.yourdomain.com`
   - Set `JWT_SECRET`, `ADMIN_PASSWORD`, `ANTHROPIC_API_KEY`, `POSTIZ_API_KEY`, `GOOGLE_CREDENTIALS_FILE`, and `SMTP_*`.

## 3. Reverse Proxy (HTTPS via Caddy)
Meta OAuth callbacks and Instagram Graph API media downloads require public HTTPS:
```bash
sudo cp ~/sidecar/deploy/Caddyfile.example /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

## 4. Start Both Stacks
```bash
chmod +x ~/sidecar/deploy/stack.sh
~/sidecar/deploy/stack.sh up
~/sidecar/deploy/stack.sh status
```
