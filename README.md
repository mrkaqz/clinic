# Saimoon Finance - Deploy

Image: `ghcr.io/mrkaqz/clinic:latest` (amd64 + arm64).

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `APP_SECRET_KEY` | yes | Long random string (signs cookies, encrypts stored secrets). Generate: `openssl rand -base64 48`. Keep it stable. |
| `BACKUP_PASSPHRASE` | no | Passphrase for encrypted backups. |
| `COOKIE_SECURE` | no | Default `true` (needs HTTPS, e.g. Cloudflare Tunnel). Set `false` only for plain-HTTP testing. |
| `TZ` | no | Default `Asia/Bangkok`. |

Data (SQLite database, uploaded files) is stored in the volume mounted at `/data`. Port: `8000`.

## Docker Compose

```bash
mkdir -p data && sudo chown 10001:10001 data   # container runs as uid 10001
export APP_SECRET_KEY="$(openssl rand -base64 48)"   # or put it in a .env file next to docker-compose.yml
export BACKUP_PASSPHRASE="change-me"
docker compose up -d
```

## Portainer

1. Stacks > Add stack > Web editor, paste `docker-compose.yml`.
2. Under Environment variables add `APP_SECRET_KEY` (and optionally `BACKUP_PASSPHRASE`).
3. Make sure the host folder for `./data` exists and is owned by uid 10001 (or use a named volume).
4. Deploy the stack. App listens on `http://<host>:8000`.

Cloudflare Tunnel: point the public hostname at `http://<host>:8000`.

## First admin

Open the site. With no users yet it redirects to `/setup-first-admin`; create the Admin account there (the page disappears afterwards). Then add other users under Users.

## Update

```bash
docker compose pull && docker compose up -d
```

(Portainer: stack > Pull and redeploy.) Database migrations run automatically on start.

Health check: `GET /healthz`.
