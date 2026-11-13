"""shopgoodwill-mcp: remote MCP server (streamable HTTP) behind single-user OAuth 2.1.

The MCP endpoint is <MCP_PUBLIC_URL>/mcp. The OAuth authorization server is built in (auth.py).
Config (env):
  MCP_PUBLIC_URL    https://shopgoodwill.example.com   (issuer; the MCP URL is this + /mcp)
  MCP_SECRETS       /secrets/auth.env        (mode 600, password hash + TOTP secret)
  MCP_STATE         /state                   (OAuth store + rotated logs)
  MCP_TRUSTED_PROXY <reverse proxy IP>       (only it may set CF-Connecting-IP / X-Real-IP)
  MCP_EXTRA_HOSTS   ""                       (extra Host headers to accept, e.g. for LAN tests)

Domain logic lives in tools.py. This file is plumbing: auth wiring, audit/rate-limit wrapper,
outer ASGI guard. Register each tool here with @mcp.tool + @audited().
"""

from __future__ import annotations

import functools
import json
import logging
import os
import time
from collections import defaultdict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Literal

import anyio
import uvicorn
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

import tools
from auth import SCOPE, SingleUserProvider

PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", "http://localhost:8000").rstrip("/")
MCP_URL = PUBLIC_URL + "/mcp"
STATE = Path(os.environ.get("MCP_STATE", "/state"))
SECRETS = os.environ.get("MCP_SECRETS", "/secrets/auth.env")
TRUSTED_PROXIES = {p.strip() for p in os.environ.get("MCP_TRUSTED_PROXY", "").split(",") if p.strip()}
EXTRA_HOSTS = [h.strip() for h in os.environ.get("MCP_EXTRA_HOSTS", "").split(",") if h.strip()]

# ------------------------------------------------------------------ logging
(STATE / "logs").mkdir(parents=True, exist_ok=True)
fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%dT%H:%M:%S%z")
fh = RotatingFileHandler(STATE / "logs" / "shopgoodwill-mcp.log", maxBytes=5_000_000, backupCount=5)
fh.setFormatter(fmt)
sh = logging.StreamHandler()
sh.setFormatter(fmt)
logging.basicConfig(level=logging.INFO, handlers=[fh, sh])
for noisy in ("uvicorn.access", "mcp.server.streamable_http_manager", "mcp.server.lowlevel.server"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("mcp.req")


# ------------------------------------------------------------------- limits
class Bucket:
    """Token bucket per key: `rate` tokens per `per` seconds, burst = rate."""

    def __init__(self, rate: int, per: float):
        self.rate, self.per = rate, per
        self.state: dict[str, tuple[float, float]] = defaultdict(lambda: (float(rate), time.monotonic()))

    def take(self, key: str) -> bool:
        tokens, last = self.state[key]
        now = time.monotonic()
        tokens = min(self.rate, tokens + (now - last) * self.rate / self.per)
        if tokens < 1:
            self.state[key] = (tokens, now)
            return False
        self.state[key] = (tokens - 1, now)
        if len(self.state) > 5000:  # bound memory
            for k in list(self.state)[:1000]:
                del self.state[k]
        return True


IP_HTTP = Bucket(240, 60)        # any HTTP request, per client IP
IP_AUTH = Bucket(30, 60)         # /register /authorize /token /login /revoke, per IP
CLIENT_TOOLS = Bucket(60, 60)    # tool calls per OAuth client
CLIENT_HEAVY = Bucket(20, 60)    # search tools: each call can make up to 4 requests to ShopGoodwill
MAX_BODY = 64 * 1024

# --------------------------------------------------------------------- app
provider = SingleUserProvider(str(STATE / "auth.db"), SECRETS, PUBLIC_URL, MCP_URL)
public_host = PUBLIC_URL.split("://", 1)[1]

mcp = FastMCP(
    "shopgoodwill",
    instructions=tools.INSTRUCTIONS,
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=MCP_URL,
        validate_token_resource=True,
        required_scopes=[SCOPE],
        client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                              default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
    ),
    host="0.0.0.0",
    port=8000,
    stateless_http=True,   # no server-side sessions: restarts and multiple clients are painless
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public_host, *EXTRA_HOSTS],
        allowed_origins=[PUBLIC_URL, "https://claude.ai", "https://claude.com"],
    ),
)

# openWorldHint: the tools query a third-party website.
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)


def _client_id() -> str:
    tok = get_access_token()
    return tok.client_id if tok else "-"


def audited(limit: Bucket | None = None):
    """Log every tool call (tool, args, client, result, ms) and apply per-client rate limits.
    Runs the (sync) tool function in a worker thread so slow I/O never blocks the event loop.
    Exceptions become a generic error dict: tracebacks go to the log, never to the client."""

    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            cid = _client_id()
            t0 = time.monotonic()
            argtxt = json.dumps(kwargs, default=str, ensure_ascii=False)[:400]
            if not CLIENT_TOOLS.take(cid) or (limit and not limit.take(cid)):
                log.warning("tool=%s client=%s args=%s result=rate_limited", fn.__name__, cid, argtxt)
                return {"error": "Rate limit reached for this client. Wait a minute and retry."}
            status = "ok"
            try:
                out = await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
                if isinstance(out, dict) and "error" in out:
                    status = "error:" + str(out["error"])[:80]
                return out
            except Exception as e:
                status = f"exception:{type(e).__name__}"
                logging.getLogger("mcp.tools").exception("tool %s failed", fn.__name__)
                return {"error": "Internal error while running this tool. It has been logged."}
            finally:
                log.info("tool=%s client=%s args=%s result=%s ms=%d", fn.__name__, cid, argtxt, status,
                         (time.monotonic() - t0) * 1000)

        return wrapper

    return deco


# ------------------------------------------------------------------- tools
# One block per tool. Keep the docstring precise: it is what Claude reads to decide how to call it.
# structured_output=False keeps results as plain text/JSON content (smaller, works in every client).

IDs = Annotated[list[int] | None, Field(description="Category/seller IDs (max 60).")]
Page = Annotated[int, Field(ge=1, description="1-based page. page x page_size may not pass 10,000.")]
PageSize = Annotated[int, Field(ge=1, le=100, description="Items per page, 1-100.")]
Kw = Annotated[list[str] | None, Field(description="Drop items whose TITLE contains any of these words "
                                                   "(case-insensitive, whole word). Adds to the server's blocklist.")]


@mcp.tool(annotations=RO, structured_output=False)
@audited(CLIENT_HEAVY)
def sgw_search_listings(
    query: str = "",
    include_category_ids: IDs = None,
    exclude_category_ids: IDs = None,
    seller_ids: IDs = None,
    min_price: float | None = None,
    max_price: float | None = None,
    buy_now_only: bool = False,
    pickup: Literal["any", "pickup_only", "no_pickup"] = "any",
    search_descriptions: bool = False,
    exclude_keywords: Kw = None,
    sort: Literal["ending_soonest", "newly_listed", "most_bids", "least_bids", "lowest_price",
                  "highest_price", "title_az", "title_za"] = "ending_soonest",
    page: Page = 1,
    page_size: PageSize = 20,
) -> dict:
    """Search ACTIVE ShopGoodwill auctions and Buy Now items.

    query matches titles (and descriptions if search_descriptions). include_category_ids = union of
    categories at any level (IDs from sgw_list_categories, or category_id in results). exclude_category_ids:
    top-level ones are excluded by the request; lower levels are dropped after fetching, so `total` then
    over-counts. seller_ids from sgw_get_sellers. Prices are current price in USD.
    sort newly_listed = latest end time first (what the site calls Newly Listed).
    Returns total, capped_at_10000, has_more and compact items: id, title, price, bids, buy_now_price,
    end_time (ISO, Pacific offset), time_left, category path, shipping (0 usually means calculated at
    checkout), seller, image, url. Use sgw_get_listing for details."""
    return tools.search_listings(query=query, include_category_ids=include_category_ids,
                                 exclude_category_ids=exclude_category_ids, seller_ids=seller_ids,
                                 min_price=min_price, max_price=max_price, buy_now_only=buy_now_only, pickup=pickup,
                                 search_descriptions=search_descriptions, exclude_keywords=exclude_keywords,
                                 sort=sort, page=page, page_size=page_size)


@mcp.tool(annotations=RO, structured_output=False)
@audited()
def sgw_get_listing(
    item_id: Annotated[int, Field(gt=0, description="Item ID from search results or shopgoodwill.com/item/<id>.")],
    description_max_chars: Annotated[int, Field(ge=200, le=20000)] = 3000,
    include_bid_history: bool = True,
    include_policies: bool = False,
) -> dict:
    """Full details for one ShopGoodwill item (active or ended): current/starting price, next minimum bid,
    reserve, start/end time, category path, seller name and pickup location, shipping carrier/handling,
    plain-text description, every image URL, and public bid history (up to 25, names masked by the site).
    include_policies adds the seller's shipping/pickup policy text."""
    return tools.get_listing(item_id, description_max_chars=description_max_chars,
                             include_bid_history=include_bid_history, include_policies=include_policies)


@mcp.tool(annotations=RO, structured_output=False)
@audited()
def sgw_list_categories(
    name: Annotated[str, Field(description="Case-insensitive substring, e.g. 'camera'.")] = "",
    parent_id: Annotated[int | None, Field(description="List the children of this category.")] = None,
) -> dict:
    """ShopGoodwill category IDs for filtering. No arguments: the 29 top-level categories with children as
    'id:name'. name: substring search over names/paths. parent_id: children of one category. Cached 24 h."""
    return tools.list_categories(name=name, parent_id=parent_id)


@mcp.tool(annotations=RO, structured_output=False)
@audited(CLIENT_HEAVY)
def sgw_search_sold(
    query: str = "",
    include_category_ids: IDs = None,
    exclude_category_ids: IDs = None,
    seller_ids: IDs = None,
    min_price: float | None = None,
    max_price: float | None = None,
    search_descriptions: bool = False,
    exclude_keywords: Kw = None,
    days_back: Annotated[int, Field(ge=1, le=90, description="Days back, max ~90 kept by the site.")] = 30,
    include_unsold: bool = False,
    sort: Literal["recently_ended", "oldest_first", "highest_price", "lowest_price", "most_bids"] = "recently_ended",
    page: Page = 1,
    page_size: PageSize = 20,
) -> dict:
    """CLOSED ShopGoodwill auctions with final prices, for valuing items. Only auctions that got bids are
    returned unless include_unsold. price_stats_this_page gives count/min/median/mean/max of the sold items
    on this page. Same filters as sgw_search_listings."""
    return tools.search_sold(query=query, include_category_ids=include_category_ids,
                             exclude_category_ids=exclude_category_ids, seller_ids=seller_ids, min_price=min_price,
                             max_price=max_price, search_descriptions=search_descriptions,
                             exclude_keywords=exclude_keywords, days_back=days_back, include_unsold=include_unsold,
                             sort=sort, page=page, page_size=page_size)


@mcp.tool(annotations=RO, structured_output=False)
@audited()
def sgw_get_sellers(
    query: Annotated[str, Field(description="Substring of state/city/name, e.g. 'Portland'.")] = "",
    state: Annotated[str, Field(max_length=2, description="Two-letter state code, e.g. 'CA'.")] = "",
) -> dict:
    """Goodwill stores selling on ShopGoodwill: seller_id, state, city, organization. Cached 24 h."""
    return tools.get_sellers(query=query, state=state)


@mcp.tool(annotations=RO, structured_output=False)
@audited()
def sgw_status() -> dict:
    """Server status: start time, last successful ShopGoodwill API call, last API error, cache age."""
    return tools.status()


# ------------------------------------------------------------ custom routes
def client_ip(req) -> str:
    peer = req.client.host if req.client else "?"
    if peer in TRUSTED_PROXIES:
        return req.headers.get("cf-connecting-ip") or req.headers.get("x-real-ip") or peer
    return peer


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    return await provider.login(request, client_ip(request))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> Response:
    # always 200 while the process serves (Docker healthcheck); body can carry data state
    return PlainTextResponse("ok " + tools.health() + "\n")


@mcp.custom_route("/", methods=["GET"])
async def root(request: Request) -> Response:
    return PlainTextResponse("shopgoodwill-mcp. MCP endpoint: /mcp (OAuth required).\n")


# ------------------------------------------------------------ outer guard
AUTH_PATHS = ("/register", "/authorize", "/token", "/login", "/revoke")
SEC_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"cache-control", b"no-store"),
]


class Guard:
    """Outermost ASGI layer: per-IP rate limits, body cap, security headers, access log.
    Never logs Authorization headers, query strings, or bodies (tokens/codes live there)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        req = Request(scope)
        ip = client_ip(req)
        path = scope.get("path", "")
        t0 = time.monotonic()
        status_holder = {"s": 0}

        async def deny(code: int, msg: str):
            status_holder["s"] = code
            await JSONResponse({"error": msg}, status_code=code, headers={"retry-after": "60"})(scope, receive, send)

        if not IP_HTTP.take(ip) or (path.startswith(AUTH_PATHS) and not IP_AUTH.take(ip)):
            await deny(429, "rate limited")
        elif int(req.headers.get("content-length") or 0) > MAX_BODY:
            await deny(413, "request too large")
        else:
            received = {"n": 0}

            async def recv():
                msg = await receive()
                if msg["type"] == "http.request":
                    received["n"] += len(msg.get("body", b""))
                    if received["n"] > MAX_BODY:
                        raise ValueError("body too large")
                return msg

            async def snd(msg):
                if msg["type"] == "http.response.start":
                    status_holder["s"] = msg["status"]
                    msg = dict(msg)
                    msg["headers"] = list(msg.get("headers", [])) + SEC_HEADERS
                await send(msg)

            await self.app(scope, recv, snd)
        logging.getLogger("mcp.http").info(
            "ip=%s %s %s status=%s ms=%d ua=%r", ip, scope.get("method"), path, status_holder["s"],
            (time.monotonic() - t0) * 1000, (req.headers.get("user-agent") or "")[:80])


app = Guard(mcp.streamable_http_app())

if __name__ == "__main__":
    if not provider.configured():
        logging.getLogger("mcp").warning("login not configured: run ctl.py init (all sign-ins will fail)")
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=False, access_log=False,
                server_header=False, timeout_graceful_shutdown=5)
