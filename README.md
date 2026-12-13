# Saimoon Finance - Deploy

Image: `ghcr.io/mrkaqz/clinic:latest` (amd64 + arm64).

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `APP_SECRET_KEY` | yes | Long random string (signs cookies, encrypts stored secrets). Generate: `openssl rand -base64 48`. Keep it stable. |
| `BACKUP_PASSPHRASE` | no | Passphrase for encrypted backups. |
| `SETUP_TOKEN` | yes, for first start | Random string required by the first-admin page (`APP_ENV=prod`). Generate: `openssl rand -base64 24`. Can be removed once the admin exists. |
| `TRUSTED_PROXY_IPS` | no | Comma list of IPs/CIDRs of your reverse proxy / cloudflared. Client-IP headers are trusted only from these. Default: loopback + private LAN ranges. |
| `FORWARDED_ALLOW_IPS` | no | uvicorn `--forwarded-allow-ips`. Default `127.0.0.1`. |
| `COOKIE_SECURE` | no | Default `true` (needs HTTPS, e.g. Cloudflare Tunnel). Set `false` only for plain-HTTP testing. |
| `TZ` | no | Default `Asia/Bangkok`. |

Data (SQLite database, uploaded files) is stored in the volume mounted at `/data`. Port: `8000`.

## Docker Compose

```bash
mkdir -p data && sudo chown 10001:10001 data   # container runs as uid 10001
export APP_SECRET_KEY="$(openssl rand -base64 48)"   # or put it in a .env file next to docker-compose.yml
export SETUP_TOKEN="$(openssl rand -base64 24)"
export BACKUP_PASSPHRASE="change-me"
docker compose up -d
```

## Portainer

1. Stacks > Add stack > Web editor, paste `docker-compose.yml`.
2. Under Environment variables add `APP_SECRET_KEY`, `SETUP_TOKEN` (and optionally `BACKUP_PASSPHRASE`).
3. Make sure the host folder for `./data` exists and is owned by uid 10001 (or use a named volume).
4. Deploy the stack. App listens on `http://<host>:8000`.

Cloudflare Tunnel: point the public hostname at `http://<host>:8000`.

Note: `TRUSTED_PROXY_IPS` defaults to trusting private LAN ranges (10/8, 172.16/12, 192.168/16, loopback); if your LAN is not trusted, set it to just the cloudflared host IP.

After first setup, set the SCB account's opening balance in Setup to the statement's brought-forward balance on the start date.

## First admin

Open the site. With no users yet it redirects to `/setup-first-admin`; enter `SETUP_TOKEN` and create the Admin account there (the page disappears afterwards). Without `SETUP_TOKEN` set, the page refuses in production. After the admin exists you can remove `SETUP_TOKEN` from the environment. Then add other users under Users.

## Update

```bash
docker compose pull && docker compose up -d
```

(Portainer: stack > Pull and redeploy.) Database migrations run automatically on start.

Health check: `GET /healthz`.
