"""End-to-end test: OAuth (DCR + PKCE + login form) then list and call tools over streamable HTTP.

python tests/e2e.py <base_url> [--host-header shopgoodwill.example.com] [--only-401]
Needs MCP_TEST_PASSWORD and MCP_TEST_TOTP_SECRET in the environment (or prompts for them).
Prints a compact transcript; exits non-zero on failure.
"""
import argparse
import asyncio
import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
from urllib.parse import parse_qs, urlparse

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import authcore  # noqa: E402

from mcp import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamablehttp_client  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("base")
ap.add_argument("--host-header")
ap.add_argument("--only-401", action="store_true")
ap.add_argument("--redirect", default="https://claude.ai/api/mcp/auth_callback")
a = ap.parse_args()
base = a.base.rstrip("/")
hdr = {"Host": a.host_header} if a.host_header else {}
res_url = f"https://{a.host_header}/mcp" if a.host_header else base + "/mcp"


def show(label, obj):
    s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    print(f"--- {label}\n{s[:1500]}")


c = httpx.Client(base_url=base, headers=hdr, timeout=30, follow_redirects=False)
r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
           headers={"accept": "application/json, text/event-stream"})
show("unauthenticated POST /mcp", f"{r.status_code} www-authenticate: {r.headers.get('www-authenticate')}")
assert r.status_code == 401
r = c.post("/mcp", json={}, headers={"authorization": "Bearer shopgoodwill_at_bogus", "accept": "application/json"})
show("bogus token", r.status_code)
assert r.status_code == 401
if a.only_401:
    sys.exit(0)

prm = c.get("/.well-known/oauth-protected-resource/mcp").json()
show("protected resource metadata", prm)
asm = c.get("/.well-known/oauth-authorization-server").json()
show("auth server metadata", {k: asm[k] for k in ("issuer", "registration_endpoint", "code_challenge_methods_supported",
                                                  "scopes_supported") if k in asm})

bad = c.post("/register", json={"redirect_uris": ["https://evil.example/cb"], "client_name": "evil",
                                "token_endpoint_auth_method": "none"})
show("DCR with foreign redirect", f"{bad.status_code} {bad.text[:200]}")
assert bad.status_code == 400

reg = c.post("/register", json={"redirect_uris": [a.redirect], "client_name": "e2e-test",
                                "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                                "response_types": ["code"]}).json()
cid = reg["client_id"]
show("DCR", {"client_id": cid})

verifier = secrets.token_urlsafe(48)
chal = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
r = c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": a.redirect,
                                "code_challenge": chal, "code_challenge_method": "S256", "state": "xyz",
                                "scope": "shopgoodwill", "resource": res_url})
assert r.status_code == 302, r.text
login_url = r.headers["location"]
req_id = parse_qs(urlparse(login_url).query)["req"][0]
show("authorize ->", re.sub(r"req=.*", "req=<redacted>", login_url))

pw = os.environ.get("MCP_TEST_PASSWORD") or getpass.getpass("password: ")
totp_secret = os.environ.get("MCP_TEST_TOTP_SECRET")
wrong = c.post("/login", data={"req": req_id, "password": pw + "x", "code": "000000"})
show("login wrong password", wrong.status_code)
assert wrong.status_code == 401
import time as _t
_t.sleep(30 - (_t.time() % 30) + 1)  # fresh TOTP step (replay protection rejects reuse)
code_now = authcore.totp_at(totp_secret, __import__("time").time()) if totp_secret else input("TOTP code: ")
r = c.post("/login", data={"req": req_id, "password": pw, "code": code_now})
assert r.status_code == 302, (r.status_code, r.text[:300])
q = parse_qs(urlparse(r.headers["location"]).query)
assert q["state"] == ["xyz"]
show("login ok -> redirect", urlparse(r.headers["location"])._replace(query="code=<redacted>&state=xyz").geturl())

tok = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": a.redirect,
                             "client_id": cid, "code_verifier": verifier, "resource": res_url}).json()
assert "access_token" in tok, tok
show("token", {k: (v if k in ("token_type", "expires_in", "scope") else "<redacted>") for k, v in tok.items()})
replay = c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": a.redirect,
                                "client_id": cid, "code_verifier": verifier})
show("code replay", replay.status_code)
assert replay.status_code == 400

ref = c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                             "client_id": cid}).json()
assert "access_token" in ref, ref
show("refresh", "ok, rotated" if ref["refresh_token"] != tok["refresh_token"] else "NOT rotated")
access = ref["access_token"]


async def tools():
    h = {"authorization": f"Bearer {access}", **hdr}
    async with streamablehttp_client(base + "/mcp", headers=h) as (rd, wr, _):
        async with ClientSession(rd, wr) as s:
            await s.initialize()
            tl = await s.list_tools()
            show("tools", [t.name for t in tl.tools])

            async def call(name, **kw):
                r = await s.call_tool(name, kw)
                parts = []
                for p in r.content:
                    if p.type == "text":
                        parts.append(p.text)
                    elif p.type == "image":
                        parts.append(f"<image {p.mimeType} {len(base64.b64decode(p.data))} bytes>")
                show(f"{name}({', '.join(f'{k}={v!r}' for k, v in kw.items())})", "\n".join(parts))
                return parts

            await call("sgw_status")
            res = await call("sgw_search_listings", query="pyrex", page_size=3)
            first = json.loads(res[0])["items"][0]["id"]
            await call("sgw_get_listing", item_id=first, description_max_chars=300, include_bid_history=False)
            await call("sgw_list_categories", name="camera")
            await call("sgw_search_sold", query="pyrex", days_back=7, page_size=3)
            await call("sgw_get_sellers", state="OR")
            # bad input: must come back as an error, not a crash
            await call("sgw_search_listings", page=251, page_size=40)
            await call("sgw_get_listing", item_id=1)

asyncio.run(tools())
rv = c.post("/revoke", data={"token": ref["refresh_token"], "client_id": cid, "client_secret": ""})
after = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
               headers={"authorization": f"Bearer {access}", "accept": "application/json, text/event-stream"})
print("revoke body:", rv.text[:200])
show("after revoke", f"revoke={rv.status_code} then /mcp={after.status_code}")
assert after.status_code == 401
print("\nE2E PASSED")
