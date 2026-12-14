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
| `COOKIE_SECURE` | no | Default `auto`: Secure cookies when opened over HTTPS (Cloudflare Tunnel), plain cookies over HTTP on the LAN. `true`/`false` force it. |
| `TZ` | no | Default `Asia/Bangkok`. |

Data (SQLite database, uploaded files) is stored in the volume mounted at `/data`. Port on the host: `4000` (container listens on 8000; change the left side of `ports` in docker-compose.yml if 4000 is taken).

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
4. Deploy the stack. App listens on `http://<host>:4000`.

Cloudflare Tunnel: point the public hostname at `http://<host>:4000`.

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

## OneDrive offsite backup (optional)

The app can upload the nightly backup, statement PDFs and monthly exports to OneDrive via Microsoft Graph.

1. Azure portal > Microsoft Entra ID > App registrations > New registration. Supported account types:
   *Accounts in any organizational directory and personal Microsoft accounts*. No redirect URI needed.
2. Authentication > Advanced settings > **Allow public client flows = Yes** > Save.
3. API permissions > Add > Microsoft Graph > Delegated: `Files.ReadWrite` and `offline_access`.
4. Copy the *Application (client) ID*. In the app open `/ops/onedrive` (Admin), paste it, choose the account type
   (`common` works for both personal and work/school; `consumers` for personal only), save, then click
   **เชื่อมต่อ OneDrive** and enter the shown code at the Microsoft device-login page.
5. Set `BACKUP_PASSPHRASE` in the container environment (backups are AES-256 encrypted by default). **Keep it
   safe and separate from the server: it is required to restore, and lost passphrase = unreadable backups.**

Files go to `/<folder>/backups`, `/statements` and `/exports/<year>` (default folder `SaimoonFinance`).
Retention on OneDrive: newest 30 daily backups plus the last backup of every month. To restore, use
**Restore** on `/ops/onedrive` (or `/ops/backup` for local files); the current database is saved as
`pre-restore-*.db.gz` first and everyone must log in again.
