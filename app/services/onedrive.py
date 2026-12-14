"""OneDrive offsite backup through Microsoft Graph (SPEC decision 16).

* Settings live in ``app_setting``; the MSAL token cache is stored encrypted (APP_SECRET_KEY).
* Device-code sign-in (msal PublicClientApplication), polled in a background thread.
* Upload (simple PUT < 4 MB, upload session in 5 MiB chunks above), list, download, delete.
* Optional AES-256-GCM file encryption with ``BACKUP_PASSPHRASE`` (format ``SMF1``).

Nothing in here logs or returns tokens; error messages are built from Graph error codes only.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
import msal
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from sqlalchemy.orm import Session

from app import crypto, settings_store
from app import db as appdb
from app.timeutil import utcnow

log = logging.getLogger(__name__)
# httpx logs full request URLs at INFO; upload-session URLs are pre-authenticated -> keep them out of logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

JOB = "onedrive"
GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Files.ReadWrite"]  # msal adds offline_access itself (passing it raises "reserved scope")
AUTHORITIES = {
    "common": "https://login.microsoftonline.com/common",
    "consumers": "https://login.microsoftonline.com/consumers",
    "organizations": "https://login.microsoftonline.com/organizations",
}
DEFAULT_FOLDER = "SaimoonFinance"

KEY_CLIENT_ID = "onedrive_client_id"
KEY_FOLDER = "onedrive_folder"
KEY_AUTHORITY = "onedrive_authority"
KEY_ENCRYPT = "onedrive_encrypt"
KEY_CACHE = "onedrive_token_cache"  # Fernet-encrypted MSAL cache
KEY_ACCOUNT = "onedrive_account"
KEY_UPLOADED = "onedrive_uploaded"  # JSON {"statements": [...], "exports": [...]}
KEY_LAST_UPLOAD = "onedrive_last_upload"

SMALL_LIMIT = 4 * 1024 * 1024
CHUNK_SIZE = 16 * 320 * 1024  # 5 MiB, multiple of 320 KiB
MAX_ATTEMPTS = 5
_sleep = time.sleep  # patched in tests


class OneDriveError(Exception):
    """Safe-to-display error (never contains tokens)."""


class OneDriveNotConnected(OneDriveError):
    pass


class BackupCryptoError(Exception):
    pass


class BackupPassphraseMissing(BackupCryptoError):
    pass


# ====================================================================== encryption (SMF1)
MAGIC = b"SMF1"
SALT_LEN, NONCE_LEN = 16, 12
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1


def get_passphrase() -> str:
    p = os.environ.get("BACKUP_PASSPHRASE", "")
    if not p:
        raise BackupPassphraseMissing(
            "ยังไม่ได้ตั้งค่า BACKUP_PASSPHRASE ใน environment (จำเป็นเมื่อเปิดการเข้ารหัสไฟล์สำรอง)")
    return p


def _derive(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P).derive(passphrase.encode("utf-8"))


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    if not passphrase:
        raise BackupPassphraseMissing("ไม่มีรหัสผ่านสำหรับเข้ารหัส")
    salt, nonce = os.urandom(SALT_LEN), os.urandom(NONCE_LEN)
    return MAGIC + salt + nonce + AESGCM(_derive(passphrase, salt)).encrypt(nonce, data, MAGIC)


def decrypt_bytes(blob: bytes, passphrase: str) -> bytes:
    if len(blob) < len(MAGIC) + SALT_LEN + NONCE_LEN + 16 or not blob.startswith(MAGIC):
        raise BackupCryptoError("ไฟล์ไม่ใช่รูปแบบไฟล์สำรองที่เข้ารหัส (SMF1)")
    if not passphrase:
        raise BackupPassphraseMissing("ไม่มีรหัสผ่านสำหรับถอดรหัส")
    salt = blob[4:4 + SALT_LEN]
    nonce = blob[4 + SALT_LEN:4 + SALT_LEN + NONCE_LEN]
    try:
        return AESGCM(_derive(passphrase, salt)).decrypt(nonce, blob[4 + SALT_LEN + NONCE_LEN:], MAGIC)
    except InvalidTag:
        raise BackupCryptoError("ถอดรหัสไม่สำเร็จ: BACKUP_PASSPHRASE ไม่ถูกต้อง หรือไฟล์เสียหาย") from None


# ====================================================================== config
@dataclass(frozen=True)
class Config:
    client_id: str
    authority: str
    folder: str
    encrypt: bool
    account: str


def clean_folder(raw: str | None) -> str:
    """Normalise a OneDrive folder path; '' / invalid -> default. Raises ValueError for bad input."""
    text = (raw or "").strip().replace("\\", "/")
    parts = [p.strip() for p in text.split("/") if p.strip()]
    if not parts:
        return DEFAULT_FOLDER
    for p in parts:
        if p in (".", "..") or re.search(r'[<>:"|?*\x00-\x1f]', p) or len(p) > 100:
            raise ValueError("ชื่อโฟลเดอร์ไม่ถูกต้อง")
    return "/".join(parts)


def load_config(db: Session, secret: str) -> Config:
    g = lambda k: settings_store.get_setting(db, k, secret)  # noqa: E731
    try:
        folder = clean_folder(g(KEY_FOLDER))
    except ValueError:
        folder = DEFAULT_FOLDER
    authority = g(KEY_AUTHORITY) or AUTHORITIES["common"]
    if authority not in AUTHORITIES.values():
        authority = AUTHORITIES["common"]
    enc = g(KEY_ENCRYPT)
    return Config(
        client_id=(g(KEY_CLIENT_ID) or "").strip(), authority=authority, folder=folder,
        encrypt=True if enc in (None, "") else enc == "1", account=g(KEY_ACCOUNT) or "",
    )


def is_connected(db: Session) -> bool:
    return settings_store.is_set(db, KEY_CACHE) and settings_store.is_set(db, KEY_CLIENT_ID)


def _put_secret(db: Session, key: str, value: str | None, secret: str) -> None:
    settings_store.set_setting(db, key, crypto.encrypt(secret, value) if value else None, secret)


def _get_secret(db: Session, key: str, secret: str) -> str | None:
    return crypto.decrypt(secret, settings_store.get_setting(db, key, secret))


def disconnect(db: Session, secret: str) -> None:
    for k in (KEY_CACHE, KEY_ACCOUNT):
        settings_store.set_setting(db, k, None, secret)
    db.commit()
    reset_caches()


# ====================================================================== MSAL / tokens
def _make_msal_app(client_id: str, authority: str, cache: msal.SerializableTokenCache):
    return msal.PublicClientApplication(client_id, authority=authority, token_cache=cache)


_token_lock = threading.Lock()
_apps: dict[tuple[str, str], list] = {}  # (client_id, authority) -> [app, cache, raw cache text it was built from]
_tokens: dict[tuple[str, str, str], tuple[str, float]] = {}  # (client_id, authority, account) -> (token, expiry)
TOKEN_SKEW = 300  # seconds before expiry at which a cached token is no longer reused


def reset_caches() -> None:
    """Forget cached msal apps and access tokens (disconnect, tests)."""
    with _token_lock:
        _apps.clear()
        _tokens.clear()


def _persist_cache(db: Session, cache: msal.SerializableTokenCache, secret: str, account: str | None = None) -> None:
    _put_secret(db, KEY_CACHE, cache.serialize(), secret)
    if account:
        settings_store.set_setting(db, KEY_ACCOUNT, account, secret)
    db.commit()


def get_token(db: Session, secret: str) -> str:
    """Access token via the cached refresh token (msal refreshes transparently).

    The msal app is reused per (client_id, authority) and the access token until 5 minutes before expiry."""
    with _token_lock:
        cfg = load_config(db, secret)
        raw = _get_secret(db, KEY_CACHE, secret)
        if not cfg.client_id or not raw:
            raise OneDriveNotConnected("ยังไม่ได้เชื่อมต่อ OneDrive")
        key = (cfg.client_id, cfg.authority)
        tkey = key + (cfg.account,)
        ent = _apps.get(key)
        if ent is None or ent[2] != raw:  # first use, or the stored cache changed behind our back (re-connect)
            _tokens.pop(tkey, None)
            cache = msal.SerializableTokenCache()
            try:
                cache.deserialize(raw)
            except Exception:
                raise OneDriveNotConnected("ข้อมูลการเชื่อมต่อ OneDrive เสียหาย กรุณาเชื่อมต่อใหม่") from None
            ent = [_make_msal_app(cfg.client_id, cfg.authority, cache), cache, raw]
            _apps[key] = ent
        hit = _tokens.get(tkey)
        if hit and hit[1] - TOKEN_SKEW > time.time():
            return hit[0]
        app, cache = ent[0], ent[1]
        accounts = app.get_accounts()
        acct = next((a for a in accounts if a.get("username") == cfg.account), accounts[0] if accounts else None)
        if acct is None:
            raise OneDriveNotConnected("ไม่พบบัญชี OneDrive ที่เชื่อมต่อ กรุณาเชื่อมต่อใหม่")
        result = app.acquire_token_silent(SCOPES, account=acct)
        if not result or "access_token" not in result:
            _apps.pop(key, None)
            raise OneDriveNotConnected("เซสชัน OneDrive หมดอายุ กรุณาเชื่อมต่อใหม่")
        if cache.has_state_changed:
            _persist_cache(db, cache, secret)
            ent[2] = cache.serialize()
        try:
            ttl = float(result.get("expires_in"))
        except (TypeError, ValueError):
            ttl = 0.0
        if ttl > 0:
            _tokens[tkey] = (result["access_token"], time.time() + ttl)
        return result["access_token"]


# ---------------------------------------------------------------- device-code flow
@dataclass
class PendingConnect:
    state: str  # pending | ok | error
    user_code: str = ""
    verification_uri: str = ""
    message: str = ""
    account: str = ""
    flow: dict | None = None


_pending: dict[str, PendingConnect] = {}
_pending_lock = threading.Lock()


def pending_for(key: str) -> PendingConnect | None:
    with _pending_lock:
        return _pending.get(key)


def clear_pending(key: str) -> None:
    with _pending_lock:
        p = _pending.pop(key, None)
    if p and p.flow and p.state == "pending":
        p.flow["expires_at"] = 0  # makes msal's polling loop stop


def _spawn(fn: Callable, *args) -> None:
    """Run ``fn`` in a daemon thread (tests replace this to run inline)."""
    threading.Thread(target=fn, args=args, daemon=True).start()


def start_device_flow(key: str, cfg: Config, secret: str) -> PendingConnect:
    """Begin device-code sign-in for admin session ``key``; polling runs in the background."""
    if not cfg.client_id:
        raise OneDriveError("ยังไม่ได้ตั้งค่า Client ID")
    clear_pending(key)
    cache = msal.SerializableTokenCache()
    app = _make_msal_app(cfg.client_id, cfg.authority, cache)
    try:
        flow = app.initiate_device_flow(scopes=SCOPES)
    except Exception as exc:
        raise OneDriveError(f"เริ่มการเชื่อมต่อไม่สำเร็จ ({type(exc).__name__})") from None
    if "user_code" not in flow:
        raise OneDriveError(f"เริ่มการเชื่อมต่อไม่สำเร็จ: {flow.get('error', 'unknown')}")
    pend = PendingConnect("pending", flow["user_code"], flow.get("verification_uri", "https://microsoft.com/devicelogin"),
                          flow=flow)
    with _pending_lock:
        _pending[key] = pend
    _spawn(_poll_device_flow, key, pend, app, cache, flow, secret)
    return pend


def _poll_device_flow(key: str, pend: PendingConnect, app, cache, flow: dict, secret: str) -> None:
    try:
        result = app.acquire_token_by_device_flow(flow)  # blocks, polling Azure every `interval` s
    except Exception as exc:
        pend.state, pend.message = "error", f"เชื่อมต่อไม่สำเร็จ ({type(exc).__name__})"
        return
    if not result or "access_token" not in result:
        code = (result or {}).get("error", "unknown")
        pend.state = "error"
        pend.message = "หมดเวลา กรุณาลองใหม่" if code in ("authorization_pending", "expired_token") \
            else f"เชื่อมต่อไม่สำเร็จ ({code})"
        return
    claims = result.get("id_token_claims") or {}
    username = claims.get("preferred_username") or ""
    if not username:
        accts = app.get_accounts()
        username = accts[0].get("username", "") if accts else ""
    try:
        with appdb.SessionLocal() as db:
            _persist_cache(db, cache, secret, username or None)
    except Exception as exc:
        log.exception("could not persist onedrive token cache")
        pend.state, pend.message = "error", f"บันทึกการเชื่อมต่อไม่สำเร็จ ({type(exc).__name__})"
        return
    pend.state, pend.account, pend.message = "ok", username, "เชื่อมต่อแล้ว"
    pend.flow = None


# ====================================================================== Graph client
def _enc_path(*parts: str) -> str:
    segs = []
    for part in parts:
        segs += [quote(s, safe="") for s in part.split("/") if s]
    return "/".join(segs)


def _graph_error(resp: httpx.Response) -> OneDriveError:
    code = ""
    try:
        code = str((resp.json().get("error") or {}).get("code", ""))
    except Exception:
        pass
    return OneDriveError(f"Graph API ตอบ {resp.status_code}" + (f" ({code})" if code else ""))


class GraphClient:
    def __init__(self, token_provider: Callable[[], str], folder: str, http: httpx.Client | None = None):
        self._token = token_provider
        self.folder = folder
        self._http = http

    # -- plumbing
    def _client(self) -> httpx.Client:
        return self._http or httpx.Client(timeout=httpx.Timeout(120, connect=20), follow_redirects=True)

    def _request(self, method: str, url: str, *, auth: bool = True, ok: tuple[int, ...] = (200, 201, 202, 204),
                 **kw) -> httpx.Response:
        own = self._http is None
        client = self._client()
        try:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                headers = dict(kw.get("headers") or {})
                if auth:
                    headers["Authorization"] = "Bearer " + self._token()
                try:
                    resp = client.request(method, url, **{**kw, "headers": headers})
                except httpx.TransportError as exc:
                    if attempt == MAX_ATTEMPTS:
                        raise OneDriveError(f"เชื่อมต่อ OneDrive ไม่ได้ ({type(exc).__name__})") from None
                    _sleep(min(2 ** attempt, 30))
                    continue
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < MAX_ATTEMPTS:
                    try:
                        wait = float(resp.headers.get("Retry-After", ""))
                    except ValueError:
                        wait = float(2 ** attempt)
                    _sleep(min(max(wait, 0), 120))
                    continue
                if resp.status_code not in ok:
                    raise _graph_error(resp)
                return resp
            raise OneDriveError("ส่งคำขอไปยัง OneDrive ไม่สำเร็จ")  # pragma: no cover
        finally:
            if own:
                client.close()

    def _item_path(self, subfolder: str, name: str = "") -> str:
        return _enc_path(self.folder, subfolder, name)

    # -- operations
    def upload(self, local_path: Path, remote_name: str, subfolder: str = "") -> dict:
        size = local_path.stat().st_size
        base = f"{GRAPH}/me/drive/root:/{self._item_path(subfolder, remote_name)}:"
        if size < SMALL_LIMIT:
            resp = self._request("PUT", base + "/content?@microsoft.graph.conflictBehavior=replace",
                                 content=local_path.read_bytes(),
                                 headers={"Content-Type": "application/octet-stream"})
            return resp.json() if resp.content else {}
        sess = self._request("POST", base + "/createUploadSession", json={
            "item": {"@microsoft.graph.conflictBehavior": "replace", "name": remote_name}})
        upload_url = sess.json()["uploadUrl"]
        with open(local_path, "rb") as fh:
            return self._upload_chunks(fh, upload_url, size)

    def _next_offset(self, upload_url: str, size: int) -> int:
        """Ask the upload session where it expects the next byte (``nextExpectedRanges[0]``)."""
        resp = self._request("GET", upload_url, auth=False, ok=(200,))
        ranges = (resp.json() or {}).get("nextExpectedRanges") or []
        if not ranges:
            return size  # nothing expected any more -> server already has everything
        try:
            return int(str(ranges[0]).split("-")[0])
        except ValueError:
            raise OneDriveError("OneDrive ตอบข้อมูลการอัปโหลดไม่ถูกต้อง") from None

    def _upload_chunks(self, fh, upload_url: str, size: int) -> dict:
        """PUT 5 MiB chunks. On a transport error / 5xx / 429 / 416 re-sync with the session and resume there."""
        own = self._http is None
        client = self._client()
        result: dict = {}
        start = 0
        failures = 0
        try:
            while start < size:
                fh.seek(start)
                chunk = fh.read(CHUNK_SIZE)
                end = start + len(chunk) - 1
                resp = None
                try:
                    resp = client.put(upload_url, content=chunk, headers={
                        "Content-Range": f"bytes {start}-{end}/{size}", "Content-Length": str(len(chunk))})
                except httpx.TransportError:
                    pass
                if resp is not None and resp.status_code in (200, 201, 202):
                    failures = 0
                    if resp.status_code in (200, 201):
                        if resp.content:
                            result = resp.json()
                        start = end + 1
                        continue
                    nxt = end + 1
                    try:
                        ranges = (resp.json() or {}).get("nextExpectedRanges") or []
                        if ranges:
                            nxt = int(str(ranges[0]).split("-")[0])
                    except (ValueError, TypeError):
                        pass
                    start = nxt
                    continue
                if resp is not None and resp.status_code not in (416, 429, 500, 502, 503, 504):
                    raise _graph_error(resp)
                failures += 1
                if failures > MAX_ATTEMPTS:
                    if resp is None:
                        raise OneDriveError("เชื่อมต่อ OneDrive ไม่ได้ (อัปโหลดไฟล์ขนาดใหญ่ไม่สำเร็จ)")
                    raise _graph_error(resp)
                if resp is None or resp.status_code != 416:
                    wait = float(2 ** failures)
                    if resp is not None:
                        try:
                            wait = float(resp.headers.get("Retry-After", ""))
                        except ValueError:
                            pass
                    _sleep(min(max(wait, 0), 120))
                start = self._next_offset(upload_url, size)
        finally:
            if own:
                client.close()
        return result

    def list_remote(self, subfolder: str = "") -> list[dict]:
        url: str | None = (f"{GRAPH}/me/drive/root:/{self._item_path(subfolder)}:/children"
                           "?$select=id,name,size,lastModifiedDateTime,file&$top=200")
        out: list[dict] = []
        while url:
            try:
                resp = self._request("GET", url)
            except OneDriveError as exc:
                if "404" in str(exc) and not out:
                    return []
                raise
            data = resp.json()
            out += [{"id": i["id"], "name": i["name"], "size": i.get("size", 0),
                     "modified": i.get("lastModifiedDateTime", "")}
                    for i in data.get("value", []) if "file" in i]
            url = data.get("@odata.nextLink")
        return out

    def download(self, item_id: str) -> bytes:
        return self._request("GET", f"{GRAPH}/me/drive/items/{quote(item_id, safe='')}/content").content

    def delete(self, item_id: str) -> None:
        self._request("DELETE", f"{GRAPH}/me/drive/items/{quote(item_id, safe='')}", ok=(200, 204))


def get_client(db: Session, secret: str) -> GraphClient:
    cfg = load_config(db, secret)
    if not is_connected(db):
        raise OneDriveNotConnected("ยังไม่ได้เชื่อมต่อ OneDrive")

    def provider() -> str:
        with appdb.SessionLocal() as s:
            return get_token(s, secret)

    return GraphClient(provider, cfg.folder)


# ====================================================================== remote retention
def apply_retention(client: GraphClient, keep: int | None = None) -> list[str]:
    """Delete old remote backups: newest ``keep`` (30) + last one of each month are kept."""
    from app import scheduler  # lazy: scheduler imports this module lazily too

    items = client.list_remote("backups")
    by_base: dict[str, list[dict]] = {}
    for it in items:
        base = it["name"][:-4] if it["name"].endswith(".enc") else it["name"]
        if scheduler.BACKUP_RE.match(base):
            by_base.setdefault(base, []).append(it)
    doomed = scheduler.select_backups_to_delete(list(by_base), keep or scheduler.KEEP_NEWEST)
    removed = []
    for base in doomed:
        for it in by_base[base]:
            client.delete(it["id"])
            removed.append(it["name"])
    return removed


# ====================================================================== uploads (backup / statements / exports)
def _tracked(db: Session, secret: str) -> dict[str, list[str]]:
    try:
        data = json.loads(settings_store.get_setting(db, KEY_UPLOADED, secret) or "{}")
    except ValueError:
        data = {}
    return {"statements": list(data.get("statements", [])), "exports": list(data.get("exports", []))}


def _mark(db: Session, secret: str, kind: str, key: str) -> None:
    data = _tracked(db, secret)
    if key not in data[kind]:
        data[kind].append(key)
        settings_store.set_setting(db, KEY_UPLOADED, json.dumps(data, ensure_ascii=False), secret)
        db.commit()


def upload_backup(db: Session, secret: str, client: GraphClient, cfg: Config, path: Path) -> str:
    """Upload one local ``app-*.db.gz`` (encrypted when enabled). Returns the remote name."""
    if not cfg.encrypt:
        client.upload(path, path.name, "backups")
        return path.name
    passphrase = get_passphrase()
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-enc-", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encrypt_bytes(path.read_bytes(), passphrase))
        client.upload(tmp, path.name + ".enc", "backups")
    finally:
        tmp.unlink(missing_ok=True)
    return path.name + ".enc"


def upload_files(db: Session, secret: str, client: GraphClient, files: list[Path], data_dir: Path,
                 force: bool = False) -> tuple[int, list[str]]:
    """Upload statements/exports (as-is). Tracks uploaded names; ``force`` re-uploads. -> (uploaded, errors)"""
    tracked = _tracked(db, secret)
    n, errors = 0, []
    for p in files:
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(data_dir / "exports").as_posix()
            kind, sub, key = "exports", "exports/" + "/".join(rel.split("/")[:-1]), rel
        except ValueError:
            kind, sub, key = "statements", "statements", p.name
        sub = sub.rstrip("/")
        if not force and key in tracked[kind]:
            continue
        try:
            client.upload(p, p.name, sub)
            _mark(db, secret, kind, key)
            tracked[kind].append(key)
            n += 1
        except OneDriveError as exc:
            errors.append(f"{p.name}: {exc}")
    return n, errors


def pending_extras(data_dir: Path) -> list[Path]:
    out: list[Path] = []
    for sub in ("statements", "exports"):
        d = data_dir / sub
        if d.is_dir():
            out += sorted(p for p in d.rglob("*") if p.is_file() and not p.name.startswith("."))
    return out


def set_last_upload(db: Session, secret: str) -> None:
    settings_store.set_setting(db, KEY_LAST_UPLOAD, utcnow().isoformat(timespec="seconds"), secret)
    db.commit()


def sync_after_backup(db: Session, secret: str, data_dir: Path, path: Path) -> tuple[bool, str]:
    """Upload backup, apply retention, upload new statements/exports. -> (ok, message)"""
    cfg = load_config(db, secret)
    client = get_client(db, secret)
    remote = upload_backup(db, secret, client, cfg, path)
    set_last_upload(db, secret)
    parts = [f"อัปโหลด {remote}"]
    problems: list[str] = []
    try:
        removed = apply_retention(client)
        if removed:
            parts.append(f"ลบไฟล์เก่า {len(removed)} ไฟล์")
    except OneDriveError as exc:
        problems.append(f"ลบไฟล์เก่าไม่สำเร็จ: {exc}")
    n, errs = upload_files(db, secret, client, pending_extras(data_dir), data_dir)
    if n:
        parts.append(f"อัปโหลดไฟล์เพิ่ม {n} ไฟล์")
    problems += errs
    if problems:
        return False, "; ".join(parts + problems)[:500]
    return True, ", ".join(parts)


def upload_in_background(settings, files: list[Path]) -> None:
    """Upload freshly generated exports (e.g. on month close) without blocking the caller."""
    if not files:
        return

    def run() -> None:
        from app.services import jobstatus
        secret = settings.secret_key
        try:
            with appdb.SessionLocal() as db:
                if not is_connected(db):
                    return
                client = get_client(db, secret)
                n, errs = upload_files(db, secret, client, files, settings.data_dir, force=True)
                if n:
                    set_last_upload(db, secret)
                ok = not errs
                msg = f"อัปโหลดไฟล์ส่งออก {n} ไฟล์" + (("; " + "; ".join(errs))[:400] if errs else "")
                jobstatus.record(db, JOB, ok, msg, secret)
        except Exception as exc:
            log.warning("onedrive export upload failed: %s", type(exc).__name__)
            try:
                with appdb.SessionLocal() as db:
                    jobstatus.record(db, JOB, False, safe_message(exc), secret)
            except Exception:
                pass

    _spawn(run)


def safe_message(exc: BaseException) -> str:
    if isinstance(exc, (OneDriveError, BackupCryptoError)):
        return str(exc)[:500]
    return f"{type(exc).__name__}"
