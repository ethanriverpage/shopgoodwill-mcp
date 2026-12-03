# shopgoodwill-mcp

Read-only search of [ShopGoodwill.com](https://shopgoodwill.com) listings and closed-auction prices for Claude
(or any MCP client). It cannot log in, bid, buy, favorite or change anything. It only calls ShopGoodwill's public,
unauthenticated buyer API (`https://buyerapi.shopgoodwill.com/api`) and returns small JSON.

> Not affiliated with or endorsed by Goodwill Industries or ShopGoodwill. The buyer API is undocumented and may
> change at any time. Be gentle with it: the server caps pages per call and spaces requests out.

Two front ends share one design:

| | Remote | Local |
|---|---|---|
| Where | `app/` (Python, FastMCP) in a hardened container | `stdio/` (TypeScript, `@modelcontextprotocol/sdk`) |
| Transport | streamable HTTP at `https://<your-host>/mcp` | stdio |
| Login | built-in single-user OAuth 2.1 (password + TOTP) | none (runs on your machine) |
| Clients | Claude Code, Claude desktop, claude.ai, Claude mobile | Claude Code / Claude Desktop on a machine with Node 20+ |
| Tool names | `sgw_search_listings`, `sgw_get_listing`, `sgw_list_categories`, `sgw_search_sold`, `sgw_get_sellers`, `sgw_status` | same without the `sgw_` prefix, no status tool |

**Just want it on your own computer?** Use the stdio version: see [stdio/README.md](stdio/README.md). That README
also documents the API behaviour this project relies on: 40-item pages, the 10,000-result cap, sort codes,
Pacific timestamps and how category exclusion works. `app/sgw.py` + `app/tools.py` are a port of `stdio/src/`;
change both when you change one.

## Tools

| Tool | What it does |
|---|---|
| `sgw_search_listings` | Active listings: `query`, `include_category_ids`, `exclude_category_ids`, `seller_ids`, `min_price`/`max_price`, `buy_now_only`, `pickup`, `search_descriptions`, `exclude_keywords`, `sort`, `page`, `page_size` (1–100, default 20). Returns `total`, `capped_at_10000`, `has_more` and compact items with url. |
| `sgw_get_listing` | One item in full: prices, next minimum bid, reserve, times, category, seller + pickup location, shipping, plain-text description, all image URLs, public bid history. |
| `sgw_list_categories` | Category tree / name search / children of a parent. Cached 24 h. |
| `sgw_search_sold` | Closed auctions (1–90 days) with final prices and min/median/mean/max for the page. |
| `sgw_get_sellers` | Goodwill stores: seller_id → state, city, organization. Cached 24 h. |
| `sgw_status` | Start time, last good API call, last API error, cache age. |

Limits: search tools 20 calls/min per OAuth client (each call fetches at most 4 API pages, 350 ms apart),
all tools 60/min per client, plus per-IP HTTP and auth limits. `SGW_BLOCKED_KEYWORDS` (comma list) always drops
titles containing those words.

## Remote server: how it fits together

```
Claude (Code / desktop / claude.ai / mobile) ──> HTTPS reverse proxy ──> shopgoodwill-mcp :8000
your browser ── sign-in page /login (password + TOTP) ─────────────────>   FastMCP /mcp + OAuth AS
                                                                              │ HTTPS, no auth, no cookies
                                                                              └──> buyerapi.shopgoodwill.com
```

- **Single user.** The only identity is a scrypt password hash plus a TOTP secret in `secrets/auth.env`.
  Unauthenticated `/mcp` returns `401` with `WWW-Authenticate: Bearer resource_metadata=…`, which is how Claude
  discovers the login flow.
- **Dynamic client registration is open but limited to Claude's redirect URIs** (claude.ai / claude.com callbacks)
  and loopback callbacks for native MCP clients (Claude Code, mcp-remote, goose), so nobody can register a
  client that sends codes elsewhere.
- PKCE, 1 h access tokens, 30-day rotating refresh tokens with family revocation on reuse, a login throttle and a
  TOTP replay guard. Tokens and codes are stored only as SHA-256 hashes. Authorization headers, auth query strings
  and bodies are never logged.
- The container runs read-only as a non-root user with `cap_drop: ALL`, `no-new-privileges` and **no host port**.
  The reverse proxy reaches it over a shared Docker network.
- `CF-Connecting-IP` / `X-Real-IP` are trusted only from `MCP_TRUSTED_PROXY`, so per-IP limits can't be dodged.

## Files

| Path | Role |
|---|---|
| `app/server.py` | OAuth wiring, `audited()` rate limit + audit log, `Guard` ASGI layer (per-IP limits, 64 KB body cap, security headers), and the tool registrations |
| `app/tools.py` | Tool logic: plain sync functions returning dicts or `{"error","hint"}` |
| `app/sgw.py` | ShopGoodwill client (stdlib `urllib`), request body, Pacific time, formatting, category/seller cache, exclusion plan |
| `app/auth.py`, `app/authcore.py` | Single-user OAuth 2.1 authorization server (MCP SDK provider interface) |
| `app/ctl.py` | Host CLI for the login and grants |
| `deploy/Dockerfile`, `deploy/compose.yaml`, `deploy/env.example` | Image (deps only; code is bind-mounted read-only), the compose service, and its settings |
| `deploy/npm-proxy-host.sh` | Optional: create/update the host in Nginx Proxy Manager; `disable`/`enable` is a kill switch |
| `tests/test_tools.py` | Python unit tests on recorded responses (no network) |
| `tests/e2e.py` | Full OAuth flow + every tool against a running server |
| `tests/fixtures/` | Recorded, trimmed API responses, shared with `stdio/` (refresh with `cd stdio && npm run record`) |
| `stdio/` | The TypeScript stdio server, its tests and its README |

## Deploy

Needs Docker with compose, a reverse proxy that terminates TLS for a public hostname, and a Docker network
shared with that proxy.

```bash
git clone <this repo> /opt/shopgoodwill-mcp && cd /opt/shopgoodwill-mcp
cp deploy/env.example deploy/.env && $EDITOR deploy/.env      # paths, public URL, network, IPs
. deploy/.env && mkdir -p "$SGW_CONFIG_DIR"/{secrets,state} && chmod 700 "$SGW_CONFIG_DIR"/{secrets,state}
# make sure no default ACL leaves these world-readable: getfacl "$SGW_CONFIG_DIR"/secrets
python3 app/ctl.py init                                        # sets the password, shows the TOTP secret once
cd deploy && docker compose up -d --build
docker logs --tail 20 shopgoodwill-mcp
```

`ctl.py` finds the config directory through `SGW_CONFIG_DIR` in `deploy/.env` (or `MCP_BASE`). If you deploy
from a compose manager that keeps its own project folder, copy both `compose.yaml` and `.env` there.

Point the reverse proxy at `http://<SGW_IP>:8000`. Pass the client IP (`X-Real-IP`, or `CF-Connecting-IP` behind
Cloudflare), allow small request bodies (64 KB is plenty) and don't buffer responses. With Nginx Proxy Manager,
`deploy/npm-proxy-host.sh` does this for you.

Day to day:

```bash
docker restart shopgoodwill-mcp                               # after a change in app/ (code is bind-mounted)
cd deploy && docker compose up -d --build                     # after a Dockerfile or compose change
docker run --rm -v "$PWD":/w:ro -w /w shopgoodwill-mcp:local python -m unittest discover -s tests -v
tail -f "$SGW_CONFIG_DIR"/state/logs/shopgoodwill-mcp.log      # mcp.http access, mcp.req tool calls, mcp.auth
```

## Verify

```bash
H=https://shopgoodwill.example.com
curl -s -o /dev/null -w '%{http_code}\n' -X POST $H/mcp                          # 401
curl -s $H/.well-known/oauth-protected-resource/mcp                              # JSON
curl -s -o /dev/null -w '%{http_code}\n' $H/register -H 'content-type: application/json' \
  -d '{"redirect_uris":["https://evil.example/cb"]}'                             # 400
docker run --rm -it -v "$PWD":/w:ro shopgoodwill-mcp:local python /w/tests/e2e.py $H   # full flow; asks for password + TOTP
```

Check that the log shows real client IPs, not the proxy's address.

## Connect Claude

- **Claude Code:** `claude mcp add --scope user --transport http sgw https://<your-host>/mcp`, then `/mcp` › Authenticate.
- **claude.ai** (also syncs to the desktop and mobile apps): Settings › Connectors › Add custom connector,
  URL only, and choose to register automatically.

## Credentials, revoke, kill switch

```bash
python3 app/ctl.py set-password
python3 app/ctl.py rotate-totp
python3 app/ctl.py clients                    # registered OAuth clients (one per Claude surface)
python3 app/ctl.py revoke-all [--forget-clients]
python3 app/ctl.py status
```

Secrets are re-read on each sign-in, so no restart is needed. Removing a connector in Claude does not revoke its
tokens, and a password change doesn't end existing grants; use `revoke-all`. To take it offline fast, disable the
proxy host (`deploy/npm-proxy-host.sh disable`), then `docker stop shopgoodwill-mcp`.

## Known limits

- The buyer API is unofficial; a site change can break a tool. The tools then say so as `{"error","hint"}`.
- Totals come from the site's search index, which can briefly under-count.
- When an exclusion is applied after fetching, `total` over-counts and a page may hold fewer than `page_size`
  items (reported in `notes`/`dropped`).
- Shipping is often `0` = calculated at checkout; exact quotes need a ZIP code and aren't fetched.

## License

MIT, see [LICENSE](LICENSE).
