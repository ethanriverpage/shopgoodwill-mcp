"""Stdlib-only auth primitives shared by the server and ctl.py.

- Password: scrypt (n=2**15, r=8, p=1), stored as  scrypt$n$r$p$salt_b64$hash_b64
- Second factor: RFC 6238 TOTP (SHA1, 6 digits, 30 s), base32 secret
- Token store: SQLite. Only SHA-256 hashes of tokens/codes are stored, never the tokens.

The secrets file (MCP_SECRETS, default /secrets/auth.env) is KEY=VALUE lines, mode 600,
kept outside the data folder and outside any git repo.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import struct
import time
from pathlib import Path

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1


# ------------------------------------------------------------------ password
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P,
                       maxmem=128 * 1024 * 1024, dklen=32)
    b = lambda x: base64.b64encode(x).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b(salt)}${b(h)}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        alg, n, r, p, salt, h = stored.split("$")
        if alg != "scrypt":
            return False
        calc = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                              p=int(p), maxmem=128 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(calc, base64.b64decode(h))
    except Exception:
        return False


# ---------------------------------------------------------------------- totp
def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_at(secret: str, t: float, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    msg = struct.pack(">Q", int(t // step))
    d = hmac.new(key, msg, hashlib.sha1).digest()
    o = d[-1] & 0x0F
    code = (struct.unpack(">I", d[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def verify_totp(secret: str, code: str, window: int = 1) -> int | None:
    """Return the matched time-step (for replay protection) or None."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != 6:
        return None
    now = time.time()
    for w in range(-window, window + 1):
        t = now + w * 30
        if hmac.compare_digest(totp_at(secret, t), code):
            return int(t // 30)
    return None


def otpauth_uri(secret: str, label: str = "shopgoodwill-mcp", issuer: str = "ShopGoodwill search (read-only)") -> str:
    from urllib.parse import quote
    return f"otpauth://totp/{quote(issuer)}:{quote(label)}?secret={secret}&issuer={quote(issuer)}"


# ------------------------------------------------------------- secrets file
def read_secrets(path: str | Path) -> dict[str, str]:
    out: dict[str, str] = {}
    p = Path(path)
    if not p.is_file():
        return out
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_secrets(path: str | Path, values: dict[str, str]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# shopgoodwill-mcp auth secrets. Mode 600. Managed by ctl.py - do not commit.\n")
        for k, v in values.items():
            f.write(f"{k}={v}\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


# --------------------------------------------------------------- token store
def thash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(
  client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created REAL NOT NULL, last_used REAL);
CREATE TABLE IF NOT EXISTS pending(
  req_id TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS codes(
  hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, data TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens(
  hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL, scopes TEXT NOT NULL,
  expires REAL, resource TEXT, family TEXT NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS tokens_family ON tokens(family);
CREATE INDEX IF NOT EXISTS tokens_client ON tokens(client_id);
CREATE TABLE IF NOT EXISTS totp_used(step INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS login_fail(ts REAL NOT NULL, ip TEXT NOT NULL);
"""


def open_store(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=10, isolation_level=None, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return con


def revoke_all(con: sqlite3.Connection, forget_clients: bool = False) -> dict:
    n_tok = con.execute("DELETE FROM tokens").rowcount
    con.execute("DELETE FROM codes")
    con.execute("DELETE FROM pending")
    n_cli = 0
    if forget_clients:
        n_cli = con.execute("DELETE FROM clients").rowcount
    return {"tokens_revoked": n_tok, "clients_removed": n_cli}


def list_clients(con: sqlite3.Connection) -> list[dict]:
    out = []
    for cid, info, created, last in con.execute(
            "SELECT client_id, info, created, last_used FROM clients ORDER BY created"):
        i = json.loads(info)
        live = con.execute("SELECT COUNT(*) FROM tokens WHERE client_id=? AND (expires IS NULL OR expires>?)",
                           (cid, time.time())).fetchone()[0]
        out.append({
            "client_id": cid, "name": i.get("client_name"),
            "redirect_uris": i.get("redirect_uris"),
            "registered": time.strftime("%Y-%m-%d %H:%M", time.localtime(created)),
            "last_used": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else None,
            "live_tokens": live,
        })
    return out
