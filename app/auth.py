"""Single-user OAuth 2.1 authorization server for shopgoodwill-mcp.

Implements the MCP SDK's OAuthAuthorizationServerProvider:
  - Dynamic Client Registration (RFC 7591), restricted to Claude's redirect URIs
    plus loopback callbacks for native MCP clients (RFC 8252):
      https://claude.ai/api/mcp/auth_callback, https://claude.com/api/mcp/auth_callback,
      http://localhost:<any>/(callback|oauth/callback|oauth_callback),
      http://127.0.0.1:<any>/(callback|oauth/callback|oauth_callback)
    (Claude Code, mcp-remote, goose)
  - Authorization code + PKCE S256 (enforced by the SDK's token handler)
  - The /authorize step sends the browser to /login, where the ONE account
    (password + TOTP from the secrets file) must be entered. No other identity exists.
  - Access tokens 1 h, refresh tokens 30 d, rotated on every refresh; reuse of a rotated
    refresh token revokes the whole token family.
  - Only SHA-256 hashes of codes/tokens are stored.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import time
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

import authcore

log = logging.getLogger("mcp.auth")

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
PENDING_TTL = 900
MAX_CLIENTS = 100
SUBJECT = "owner"
SCOPE = "shopgoodwill"  # must match required_scopes in server.py

FIXED_REDIRECTS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
LOOPBACK = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?/(callback|oauth/callback|oauth_callback)$")  # Claude Code; mcp-remote; goose

# login throttling
FAIL_WINDOW = 900
FAIL_PER_IP = 5
FAIL_GLOBAL_HOUR = 20


def redirect_allowed(uri: str) -> bool:
    return uri in FIXED_REDIRECTS or bool(LOOPBACK.match(uri))


class SingleUserProvider:
    def __init__(self, store_path: str, secrets_path: str, issuer: str, resource: str):
        self.db = authcore.open_store(store_path)
        self.secrets_path = secrets_path
        self.issuer = issuer.rstrip("/")
        self.resource = resource

    # ------------------------------------------------------------ helpers
    def _secrets(self) -> dict[str, str]:
        return authcore.read_secrets(self.secrets_path)  # re-read each time: rotation needs no restart

    def configured(self) -> bool:
        s = self._secrets()
        return bool(s.get("MCP_PASSWORD_HASH") and s.get("MCP_TOTP_SECRET"))

    def _issue(self, client_id: str, scopes: list[str], resource: str | None, family: str) -> OAuthToken:
        now = time.time()
        at, rt = "shopgoodwill_at_" + secrets.token_urlsafe(32), "shopgoodwill_rt_" + secrets.token_urlsafe(40)
        sc = " ".join(scopes)
        self.db.execute("INSERT INTO tokens VALUES(?,?,?,?,?,?,?,?)",
                        (authcore.thash(at), "access", client_id, sc, now + ACCESS_TTL, resource, family, now))
        self.db.execute("INSERT INTO tokens VALUES(?,?,?,?,?,?,?,?)",
                        (authcore.thash(rt), "refresh", client_id, sc, now + REFRESH_TTL, resource, family, now))
        self.db.execute("UPDATE clients SET last_used=? WHERE client_id=?", (now, client_id))
        return OAuthToken(access_token=at, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=sc or None, refresh_token=rt)

    def _gc(self) -> None:
        now = time.time()
        self.db.execute("DELETE FROM tokens WHERE expires IS NOT NULL AND expires < ?", (now - 86400,))
        self.db.execute("DELETE FROM codes WHERE expires < ?", (now,))
        self.db.execute("DELETE FROM pending WHERE created < ?", (now - PENDING_TTL,))
        self.db.execute("DELETE FROM login_fail WHERE ts < ?", (now - 86400,))
        self.db.execute("DELETE FROM totp_used WHERE step < ?", (int(now // 30) - 10,))
        # forget registrations that never got (or no longer hold) any token after 30 days
        self.db.execute(
            "DELETE FROM clients WHERE created < ? AND client_id NOT IN (SELECT client_id FROM tokens)",
            (now - 30 * 86400,))

    # -------------------------------------------------- provider protocol
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        r = self.db.execute("SELECT info FROM clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(r[0]) if r else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        bad = [u for u in uris if not redirect_allowed(u)]
        if not uris or bad:
            log.warning("registration refused, redirect_uris=%s", uris)
            raise RegistrationError(error="invalid_redirect_uri",
                                    error_description="Only Claude's redirect URIs and loopback MCP client callbacks are accepted.")
        self._gc()
        n = self.db.execute("SELECT COUNT(*) FROM clients").fetchone()[0]
        if n >= MAX_CLIENTS:
            raise RegistrationError(error="invalid_client_metadata",
                                    error_description="Client registration limit reached.")
        self.db.execute("INSERT INTO clients(client_id, info, created) VALUES(?,?,?)",
                        (client_info.client_id, client_info.model_dump_json(), time.time()))
        log.info("client registered id=%s name=%r redirects=%s",
                 client_info.client_id, client_info.client_name, uris)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.resource.rstrip("/"):
            raise AuthorizeError(error="invalid_request",
                                 error_description="resource does not match this server")
        req_id = secrets.token_urlsafe(24)
        self.db.execute("INSERT INTO pending VALUES(?,?,?,?)",
                        (req_id, client.client_id, params.model_dump_json(), time.time()))
        return f"{self.issuer}/login?req={req_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        r = self.db.execute("SELECT client_id, data, expires FROM codes WHERE hash=?",
                            (authcore.thash(authorization_code),)).fetchone()
        if not r or r[0] != client.client_id or r[2] < time.time():
            return None
        d = json.loads(r[1])
        return AuthorizationCode(code=authorization_code, **d)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        cur = self.db.execute("DELETE FROM codes WHERE hash=?", (authcore.thash(authorization_code.code),))
        if cur.rowcount != 1:
            raise TokenError(error="invalid_grant", error_description="authorization code already used")
        tok = self._issue(client.client_id, authorization_code.scopes,
                          authorization_code.resource or self.resource, secrets.token_hex(8))
        log.info("tokens issued (code) client=%s", client.client_id)
        return tok

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        r = self.db.execute("SELECT kind, client_id, scopes, expires, resource, family FROM tokens WHERE hash=?",
                            (authcore.thash(refresh_token),)).fetchone()
        if not r or r[1] != client.client_id:
            return None
        if r[0] == "refresh_used":
            # replay of a rotated refresh token: assume theft, kill the family
            self.db.execute("DELETE FROM tokens WHERE family=?", (r[5],))
            log.warning("refresh token reuse detected; family %s revoked (client=%s)", r[5], client.client_id)
            return None
        if r[0] != "refresh" or (r[3] and r[3] < time.time()):
            return None
        return RefreshToken(token=refresh_token, client_id=r[1], scopes=r[2].split(),
                            expires_at=int(r[3]) if r[3] else None, resource=r[4], subject=SUBJECT)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        h = authcore.thash(refresh_token.token)
        r = self.db.execute("SELECT family FROM tokens WHERE hash=? AND kind='refresh'", (h,)).fetchone()
        if not r:
            raise TokenError(error="invalid_grant", error_description="refresh token is not valid")
        fam = r[0]
        self.db.execute("UPDATE tokens SET kind='refresh_used' WHERE hash=?", (h,))
        self.db.execute("DELETE FROM tokens WHERE family=? AND kind='access'", (fam,))
        tok = self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource, fam)
        log.info("tokens refreshed client=%s", client.client_id)
        return tok

    async def load_access_token(self, token: str) -> AccessToken | None:
        r = self.db.execute("SELECT client_id, scopes, expires, resource FROM tokens WHERE hash=? AND kind='access'",
                            (authcore.thash(token),)).fetchone()
        if not r or (r[2] and r[2] < time.time()):
            return None
        return AccessToken(token=token, client_id=r[0], scopes=r[1].split(),
                           expires_at=int(r[2]) if r[2] else None, resource=r[3], subject=SUBJECT)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        r = self.db.execute("SELECT family FROM tokens WHERE hash=?", (authcore.thash(token.token),)).fetchone()
        if r:
            self.db.execute("DELETE FROM tokens WHERE family=?", (r[0],))
            log.info("token family revoked by client=%s", token.client_id)

    # ------------------------------------------------------- login page
    def _throttled(self, ip: str) -> bool:
        now = time.time()
        ip_fails = self.db.execute("SELECT COUNT(*) FROM login_fail WHERE ip=? AND ts>?",
                                   (ip, now - FAIL_WINDOW)).fetchone()[0]
        all_fails = self.db.execute("SELECT COUNT(*) FROM login_fail WHERE ts>?", (now - 3600,)).fetchone()[0]
        return ip_fails >= FAIL_PER_IP or all_fails >= FAIL_GLOBAL_HOUR

    async def login(self, request: Request, ip: str) -> Response:
        if request.method == "GET":
            req_id = request.query_params.get("req", "")
        else:
            form = await request.form()
            req_id = str(form.get("req", ""))
        row = self.db.execute("SELECT client_id, params, created FROM pending WHERE req_id=?",
                              (req_id,)).fetchone()
        if not row or row[2] < time.time() - PENDING_TTL:
            return HTMLResponse(_page("Sign-in request expired",
                                      "<p>This sign-in link has expired. Start the connection again from Claude.</p>"),
                                status_code=400)
        client = await self.get_client(row[0])
        params = AuthorizationParams.model_validate_json(row[1])
        if client is None:
            return HTMLResponse(_page("Unknown client", "<p>Start the connection again from Claude.</p>"),
                                status_code=400)

        error = ""
        if request.method == "POST":
            if not self.configured():
                error = "Server login is not configured yet (run ctl.py init on the server)."
            elif self._throttled(ip):
                log.warning("login throttled ip=%s", ip)
                return HTMLResponse(_page("Too many attempts", "<p>Too many failed sign-ins. Try again later.</p>"),
                                    status_code=429)
            else:
                s = self._secrets()
                pw_ok = authcore.verify_password(str(form.get("password", "")), s["MCP_PASSWORD_HASH"])
                step = authcore.verify_totp(s["MCP_TOTP_SECRET"], str(form.get("code", "")))
                replay = step is not None and self.db.execute(
                    "SELECT 1 FROM totp_used WHERE step=?", (step,)).fetchone() is not None
                if pw_ok and step is not None and not replay:
                    self.db.execute("INSERT OR IGNORE INTO totp_used VALUES(?)", (step,))
                    self.db.execute("DELETE FROM pending WHERE req_id=?", (req_id,))
                    code = secrets.token_urlsafe(32)
                    data = {
                        "scopes": params.scopes or [SCOPE],
                        "expires_at": time.time() + CODE_TTL,
                        "client_id": client.client_id,
                        "code_challenge": params.code_challenge,
                        "redirect_uri": str(params.redirect_uri),
                        "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                        "resource": params.resource or self.resource,
                        "subject": SUBJECT,
                    }
                    self.db.execute("INSERT INTO codes VALUES(?,?,?,?)",
                                    (authcore.thash(code), client.client_id, json.dumps(data), data["expires_at"]))
                    log.info("login ok ip=%s client=%s", ip, client.client_id)
                    return RedirectResponse(
                        construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                        status_code=302)
                self.db.execute("INSERT INTO login_fail VALUES(?,?)", (time.time(), ip))
                log.warning("login failed ip=%s client=%s pw_ok=%s totp_ok=%s replay=%s",
                            ip, client.client_id, pw_ok, step is not None, replay)
                error = "Wrong password or code."

        host = urlparse(str(params.redirect_uri)).hostname or "?"
        loop_warn = ""
        if host in ("localhost", "127.0.0.1"):
            loop_warn = ("<p class=warn>This sends the sign-in to a program on <b>your own computer</b> "
                         "(Claude Code). Only continue if you just started this from Claude Code.</p>")
        body = f"""
<p>Allow <b>{html.escape(client.client_name or 'an unnamed client')}</b> to use ShopGoodwill search (read-only).</p>
<p>After sign-in you will be sent to <b>{html.escape(host)}</b>.</p>{loop_warn}
{'<p class=err>' + html.escape(error) + '</p>' if error else ''}
<form method=post autocomplete=off>
<input type=hidden name=req value="{html.escape(req_id)}">
<label>Password<input type=password name=password autocomplete=current-password required autofocus></label>
<label>Authenticator code<input name=code inputmode=numeric pattern="[0-9 ]*" maxlength=7
 autocomplete=one-time-code required></label>
<button>Sign in and allow</button>
</form>"""
        return HTMLResponse(_page("ShopGoodwill search (read-only) sign-in", body), status_code=200 if not error else 401)


def _page(title: str, body: str) -> str:
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=referrer content=no-referrer><title>{html.escape(title)}</title>
<style>
:root{{color-scheme:light dark;--bg:#f6f6f4;--fg:#1d1d1b;--card:#fff;--line:#d9d9d4;--acc:#2f5d8a;--err:#b3261e}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--fg:#ececea;--card:#20201f;--line:#3a3a37;--acc:#8fb4dc;--err:#f2867d}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}}
main{{max-width:380px;margin:8vh auto;padding:24px 20px;background:var(--card);border:1px solid var(--line);border-radius:10px}}
h1{{font-size:20px;margin:0 0 12px}} label{{display:block;margin:14px 0 4px;font-size:14px}}
input{{display:block;width:100%;box-sizing:border-box;margin-top:4px;padding:10px;font-size:16px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit}}
button{{margin-top:18px;width:100%;padding:11px;font-size:16px;border:0;border-radius:6px;background:var(--acc);color:var(--card);cursor:pointer}}
.err{{color:var(--err)}} .warn{{font-size:14px;border-left:3px solid var(--err);padding-left:8px}}
</style></head><body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
