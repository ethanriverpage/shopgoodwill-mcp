"""ShopGoodwill buyer-API client and helpers (stdlib only). Read-only.

Only the public, unauthenticated search / item-detail / category / location endpoints are used.
No cookies, no auth, and the only identifying header is a generic User-Agent.
Port of stdio/src/{api,format,catalog}.ts; behaviour and API quirks are documented in README.md.
"""

from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

API_BASE = "https://buyerapi.shopgoodwill.com/api"
SITE_BASE = "https://shopgoodwill.com"
IMAGE_BASE = "https://shopgoodwillimages.azureedge.net/production/"
API_PAGE_SIZE = 40           # the API ignores pageSize and always returns 40
MAX_TOTAL_RECORDS = 10_000   # per-query cap
MAX_API_PAGE = MAX_TOTAL_RECORDS // API_PAGE_SIZE  # 250
USER_AGENT = "shopgoodwill-mcp/0.1 (read-only search client)"
PACIFIC = ZoneInfo("America/Los_Angeles")


class UserError(Exception):
    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        self.hint = hint


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None, hint: str | None = None):
        super().__init__(message)
        self.status = status
        self.hint = hint


# ------------------------------------------------------------------ transport
class Transport:
    """Interface: tests replace this with recorded responses."""

    def get_json(self, path: str) -> Any:  # pragma: no cover
        raise NotImplementedError

    def post_json(self, path: str, body: Any) -> Any:  # pragma: no cover
        raise NotImplementedError


class HttpTransport(Transport):
    def __init__(self, timeout: float = 20.0, retries: int = 1, log: Callable[[str], None] | None = None):
        self.timeout = timeout
        self.retries = retries
        self.log = log or (lambda m: None)

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        url = API_BASE + path
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json, text/plain, */*", "User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/json"
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            if attempt:
                self.log(f"retrying {method} {path.split('?')[0]} after: {last}")
                time.sleep(0.8 * attempt)
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    text = r.read().decode("utf-8", "replace")
                    status = r.status
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    raise ApiError("Not found (HTTP 404)", 404) from None
                if e.code == 429 or e.code >= 500:
                    last = ApiError(f"ShopGoodwill API returned HTTP {e.code}", e.code,
                                    "Temporary server problem or rate limit; try again in a minute.")
                    continue
                raise ApiError(f"ShopGoodwill API returned HTTP {e.code}", e.code,
                               "The request was rejected; the API may have changed.") from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                reason = getattr(e, "reason", e)
                timed_out = isinstance(e, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(reason)
                last = ApiError(
                    f"ShopGoodwill API timed out after {self.timeout:.0f} s" if timed_out else f"Network error: {reason}",
                    None, "The site may be down or slow. Try again shortly.")
                continue
            if not text:
                raise ApiError("ShopGoodwill API returned an empty body", status)
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                raise ApiError("ShopGoodwill API returned non-JSON", status,
                               "The API may be down for maintenance or may have changed.") from None
        assert last is not None
        raise last

    def get_json(self, path: str) -> Any:
        return self._call("GET", path)

    def post_json(self, path: str, body: Any) -> Any:
        return self._call("POST", path, body)


def _pacific_mdy(now: datetime) -> str:
    return now.astimezone(PACIFIC).strftime("%m/%d/%Y")


def build_search_body(
    *, search_text: str = "", category_ids: list[int] | None = None, seller_ids: list[int] | None = None,
    low_price: float | None = None, high_price: float | None = None, buy_now_only: bool = False,
    pickup_only: bool = False, no_pickup_only: bool = False, search_descriptions: bool = False,
    closed: bool = False, closed_days_back: int = 7, sort_column: int = 1, sort_descending: bool = False,
    page: int = 1, now: datetime | None = None,
) -> dict:
    """The exact body shape the website sends (mostly strings). Quirks, all verified live:
    searchBuyNowOnly is ON for any non-empty string (even "false"); a lone categoryId does not
    filter but selectedCategoryIds (comma list, any level) does; pageSize is ignored (always 40)."""
    if not isinstance(page, int) or page < 1 or page > MAX_API_PAGE:
        raise ApiError(f"page {page} is outside 1..{MAX_API_PAGE}", None, "The API caps every query at 10,000 results.")

    def num(v: float | None, default: int) -> str:
        if v is None:
            return str(default)
        return str(int(v)) if float(v).is_integer() else str(v)

    return {
        "isSize": False, "isWeddingCatagory": "false", "isMultipleCategoryIds": False,
        "isFromHeaderMenuTab": False, "layout": "grid", "isFromHomePage": False,
        "searchText": search_text or "", "selectedGroup": "",
        "selectedCategoryIds": ",".join(str(i) for i in (category_ids or [])),
        "selectedSellerIds": ",".join(str(i) for i in (seller_ids or [])),
        "lowPrice": num(low_price, 0), "highPrice": num(high_price, 999999),
        "searchBuyNowOnly": "true" if buy_now_only else "",
        "searchPickupOnly": str(bool(pickup_only)).lower(),
        "searchNoPickupOnly": str(bool(no_pickup_only)).lower(),
        "searchOneCentShippingOnly": "false",
        "searchDescriptions": str(bool(search_descriptions)).lower(),
        "searchClosedAuctions": str(bool(closed)).lower(),
        "closedAuctionEndingDate": _pacific_mdy(now or datetime.now(timezone.utc)),
        "closedAuctionDaysBack": str(closed_days_back),
        "searchCanadaShipping": "false", "searchInternationalShippingOnly": "false",
        "sortColumn": str(sort_column), "page": str(page), "pageSize": str(API_PAGE_SIZE),
        "sortDescending": str(bool(sort_descending)).lower(), "savedSearchId": 0, "useBuyerPrefs": "true",
        "searchUSOnlyShipping": "false", "categoryLevelNo": "1", "partNumber": "", "catIds": "",
        "categoryLevel": 1, "categoryId": 0,
    }


class Api:
    def __init__(self, t: Transport):
        self.t = t

    def search(self, **kw) -> dict:
        r = self.t.post_json("/Search/ItemListing", build_search_body(**kw))
        if not isinstance(r, dict) or "searchResults" not in r:
            raise ApiError("Unexpected search response shape (no searchResults)", None, "The API may have changed.")
        return r

    def item_detail(self, item_id: int) -> dict:
        try:
            r = self.t.get_json(f"/ItemDetail/GetItemDetailModelByItemId/{item_id}")
        except ApiError as e:
            if e.status == 404:
                raise ApiError(f"Item {item_id} not found", 404,
                               "The ID may be wrong, or the listing was removed. IDs come from the search tools.") from None
            raise
        if not isinstance(r, dict) or r.get("itemId") is None:
            raise ApiError(f"No listing data for item {item_id}", None, "Check the item ID.")
        return r

    def categories(self) -> list[dict]:
        r = self.t.get_json("/Category/GetAllCategoriesByPageType?PageType=0")
        if not isinstance(r, dict) or not isinstance(r.get("data"), list):
            raise ApiError("Unexpected category response shape", None, "The API may have changed.")
        return r["data"]

    def locations(self) -> list[dict]:
        r = self.t.get_json("/Search/GetActiveLocation")
        if not isinstance(r, list):
            raise ApiError("Unexpected seller list response shape", None, "The API may have changed.")
        return r


# ------------------------------------------------------------------ formatting
_NAIVE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})")


def parse_pacific(naive: str | None) -> datetime | None:
    """API timestamps are naive Pacific time (verified against serverTime and the site's
    "Ending Date (PT)" label). Returns an aware datetime with the correct PST/PDT offset."""
    if not naive:
        return None
    m = _NAIVE.match(naive)
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, h, mi, s, tzinfo=PACIFIC)
    except ValueError:
        return None


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def time_left(end: datetime | None, now: datetime) -> str | None:
    if end is None:
        return None
    s = int((end - now).total_seconds())
    if s <= 0:
        return "ended"
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s"


def fix_image_url(u: str | None) -> str | None:
    if not u:
        return None
    u = u.replace("\\", "/")
    if re.match(r"^https?://", u, re.I):
        return u
    return IMAGE_BASE + u.lstrip("/")


def item_url(item_id: int) -> str:
    return f"{SITE_BASE}/item/{item_id}"


def r2(n: Any) -> float | int | None:
    if isinstance(n, bool) or not isinstance(n, (int, float)):
        return None
    v = round(float(n), 2)
    return int(v) if v.is_integer() else v


def html_to_text(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", s, flags=re.S | re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "\n• ", s, flags=re.I)
    s = re.sub(r"</(p|div|h[1-6]|tr|ul|ol|table)>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def truncate(s: str, n: int) -> tuple[str, bool]:
    if len(s) <= n:
        return s, False
    return s[:n].rstrip() + "…", True


def compact_item(it: dict, now: datetime) -> dict:
    end = parse_pacific(it.get("endTime"))
    out = {
        "id": it.get("itemId"),
        "title": (it.get("title") or "").strip(),
        "price": r2(it.get("currentPrice")),
        "bids": it.get("numBids") or 0,
        "end_time": iso(end),
        "time_left": time_left(end, now),
        "category": it.get("catFullName") or it.get("categoryName") or "",
        "category_id": it.get("categoryId"),
        "shipping": r2(it.get("shippingPrice")),
        "seller_id": it.get("sellerId"),
        "image": fix_image_url(it.get("imageURL")),
        "url": item_url(it.get("itemId")),
    }
    if (it.get("buyNowPrice") or 0) > 0:
        out["buy_now_price"] = r2(it["buyNowPrice"])
    return out


# ------------------------------------------------------------------ catalog
@dataclass
class Category:
    id: int
    name: str
    parent_id: int | None
    level: int
    path: list[str] = field(default_factory=list)


def flatten_categories(tree: list[dict]) -> dict[int, Category]:
    out: dict[int, Category] = {}
    for top in tree:
        if not top or not top.get("categoryId"):
            continue
        tn = top["categoryName"].strip()
        out[top["categoryId"]] = Category(top["categoryId"], tn, None, 1, [tn])
        for c in top.get("childCategories") or []:
            if not c or not c.get("categoryId"):  # level-3 placeholders carry categoryId 0
                continue
            n = c["categoryName"].strip()
            out[c["categoryId"]] = Category(c["categoryId"], n, top["categoryId"], 2, [tn, n])
    return out


def parse_seller(loc: dict) -> dict:
    # "OK - Oklahoma City - Goodwill Central Oklahoma"
    parts = [p.strip() for p in (loc.get("searchFilterNameLong") or "").split(" - ")]
    short = (loc.get("searchFilterName") or "").strip()
    state = parts[0] if parts and parts[0] else short.split(",")[0].strip()
    city = parts[1] if len(parts) > 1 else (loc.get("pickupCity") or "")
    name = " - ".join(parts[2:]) if len(parts) > 2 else (loc.get("searchFilterNameLong") or "")
    return {"seller_id": loc["sellerId"], "state": state, "city": city, "name": name, "label": short}


class TtlCache:
    def __init__(self, ttl: float, load: Callable[[], Any]):
        self.ttl, self.load = ttl, load
        self.value: Any = None
        self.at = 0.0
        self.lock = threading.Lock()

    def get(self) -> Any:
        with self.lock:
            if self.value is not None and time.monotonic() - self.at < self.ttl:
                return self.value
            self.value = self.load()
            self.at = time.monotonic()
            return self.value

    def age(self) -> float | None:
        return None if self.value is None else time.monotonic() - self.at


class Catalog:
    def __init__(self, api: Api, ttl: float = 86400):
        self.cats = TtlCache(ttl, lambda: flatten_categories(api.categories()))
        self.sellers = TtlCache(ttl, lambda: {l["sellerId"]: parse_seller(l) for l in api.locations() if l.get("sellerId")})

    def categories(self) -> dict[int, Category]:
        return self.cats.get()

    def seller_map(self) -> dict[int, dict]:
        return self.sellers.get()

    def seller_map_safe(self) -> dict[int, dict]:
        try:
            return self.sellers.get()
        except Exception:
            return {}


@dataclass
class CategoryPlan:
    api_ids: list[int]
    is_excluded: Callable[[dict], bool]
    post_filtered: bool
    notes: list[str]


def _path_starts_with(full: list[str], prefix: list[str]) -> bool:
    return len(prefix) <= len(full) and all(a.lower() == b.lower() for a, b in zip(prefix, full))


def plan_categories(include: list[int], exclude: list[int], cats: dict[int, Category]) -> CategoryPlan:
    """No exclude parameter exists, and a parent's children != the parent (items sit on parents).
    Top-level exclusions: request every other top-level ID. Lower levels: filter after fetching."""
    notes: list[str] = []
    inc = list(dict.fromkeys(include))
    exc = list(dict.fromkeys(exclude))
    exc_set = set(exc)

    unknown_inc = [i for i in inc if i not in cats]
    if unknown_inc:
        notes.append(f"Category IDs {', '.join(map(str, unknown_inc))} are not in the 2-level tree; sent as-is "
                     "(third-level IDs such as 103 Purses work).")
    if inc:
        api_ids = [i for i in inc if i not in exc_set]
        if not api_ids:
            raise UserError("Every included category is also excluded.", "Remove the overlap between include and exclude.")
    elif any(cats.get(i) and cats[i].level == 1 for i in exc):
        api_ids = [c.id for c in cats.values() if c.level == 1 and c.id not in exc_set]
        if not api_ids:
            raise UserError("All top-level categories are excluded.", "Exclude fewer categories.")
    else:
        api_ids = []

    excluded_paths = [cats[i].path for i in exc if i in cats]
    unknown_exc = [i for i in exc if i not in cats]
    if unknown_exc:
        notes.append(f"Excluded IDs {', '.join(map(str, unknown_exc))} are not in the category tree; items are "
                     "dropped when their own category ID matches.")

    def is_excluded(it: dict) -> bool:
        if not exc:
            return False
        if it.get("categoryId") in exc_set:
            return True
        full = [s.strip() for s in (it.get("catFullName") or "").split(">") if s.strip()]
        return any(_path_starts_with(full, p) for p in excluded_paths)

    def needs_post(i: int) -> bool:
        c = cats.get(i)
        if c is None or c.level != 1:
            return True
        return any((a not in cats) or (cats[a].level == 2 and cats[a].parent_id == i) for a in api_ids)

    post = any(needs_post(i) for i in exc)
    if post:
        notes.append("Some exclusions are applied after fetching, so `total` over-counts and a page can hold "
                     "fewer items than page_size.")
    return CategoryPlan(api_ids, is_excluded, post, notes)


def keyword_blocker(words: list[str]) -> Callable[[str], str | None] | None:
    clean = list(dict.fromkeys(w.strip() for w in words if w and w.strip()))
    if not clean:
        return None
    pats = [(w, re.compile(r"(?<![^\W_])" + re.escape(w) + r"(?![^\W_])", re.I)) for w in clean]

    def check(title: str) -> str | None:
        for w, p in pats:
            if p.search(title or ""):
                return w
        return None

    return check
