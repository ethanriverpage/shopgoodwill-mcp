"""Domain logic for shopgoodwill-mcp: plain sync functions returning small dicts.

server.py wraps each in @audited(). User mistakes and API failures come back as
{"error": ..., "hint": ...}; nothing here bids, buys, logs in or changes anything.
"""

from __future__ import annotations

import logging
import os
import statistics
import time
from datetime import datetime, timezone
from typing import Callable

from sgw import (
    API_PAGE_SIZE, MAX_TOTAL_RECORDS, Api, ApiError, Catalog, HttpTransport, UserError,
    compact_item, fix_image_url, html_to_text, item_url, iso, keyword_blocker, parse_pacific,
    plan_categories, r2, time_left, truncate,
)

STARTED = time.strftime("%Y-%m-%d %H:%M:%S %Z")
MAX_PAGE_SIZE = 100
MAX_API_PAGES_PER_CALL = MAX_PAGE_SIZE // API_PAGE_SIZE + 2  # 4
PAGE_DELAY_S = 0.35

INSTRUCTIONS = (
    "Read-only access to ShopGoodwill.com (Goodwill's online auction site): search live listings "
    "(sgw_search_listings), read one listing (sgw_get_listing), look up category IDs (sgw_list_categories) "
    "and stores (sgw_get_sellers), and price-check closed auctions (sgw_search_sold). Nothing here can bid, "
    "buy or log in. Times are Pacific, returned as ISO 8601 with offset. Each query reaches at most 10,000 "
    "results: narrow the search rather than paging deep. Always give the item url when recommending a listing."
)

SORTS = {
    "ending_soonest": (1, False),
    "newly_listed": (1, True),  # the site's "Newly Listed" = latest end time first
    "most_bids": (3, True),
    "least_bids": (3, False),
    "lowest_price": (4, False),
    "highest_price": (4, True),
    "title_az": (2, False),
    "title_za": (2, True),
}
SOLD_SORTS = {
    "recently_ended": (1, True),
    "oldest_first": (1, False),
    "highest_price": (4, True),
    "lowest_price": (4, False),
    "most_bids": (3, True),
}

log = logging.getLogger("mcp.sgw")


class Deps:
    def __init__(self, api: Api, catalog: Catalog, now: Callable[[], datetime] | None = None,
                 page_delay: float = PAGE_DELAY_S):
        self.api, self.catalog = api, catalog
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.page_delay = page_delay
        self.last_ok: float | None = None
        self.last_error: str | None = None


def _default_deps() -> Deps:
    api = Api(HttpTransport(log=lambda m: log.warning(m)))
    return Deps(api, Catalog(api))


DEPS = _default_deps()


def env_blocked_keywords() -> list[str]:
    return [s.strip() for s in os.environ.get("SGW_BLOCKED_KEYWORDS", "").split(",") if s.strip()]


def _err(e: Exception, deps: Deps) -> dict:
    if isinstance(e, ApiError):
        deps.last_error = f"{time.strftime('%H:%M:%S')} {e}"
    out = {"error": str(e)}
    if getattr(e, "hint", None):
        out["hint"] = e.hint
    return out


def _guard(fn):
    """Turn UserError/ApiError into {"error","hint"}; let anything else reach audited()."""
    def wrapper(*args, deps: Deps | None = None, **kw):
        d = deps or DEPS
        try:
            out = fn(d, *args, **kw)
            d.last_ok = time.time()
            return out
        except (UserError, ApiError) as e:
            return _err(e, d)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


# ------------------------------------------------------------------ search plumbing
def _paging(page: int, page_size: int) -> tuple[int, int]:
    if not isinstance(page, int) or page < 1:
        raise UserError("page must be an integer >= 1")
    if not isinstance(page_size, int) or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise UserError(f"page_size must be 1..{MAX_PAGE_SIZE}")
    offset = (page - 1) * page_size
    if offset >= MAX_TOTAL_RECORDS:
        raise UserError(
            f"page {page} x page_size {page_size} starts at result {offset + 1:,}, past the API's 10,000-result cap.",
            "Narrow the search (query, categories, price, seller) instead of paging deeper.")
    return offset, min(offset + page_size, MAX_TOTAL_RECORDS)


def _prices(lo: float | None, hi: float | None) -> None:
    if lo is not None and lo < 0:
        raise UserError("min_price must be >= 0")
    if hi is not None and hi < 0:
        raise UserError("max_price must be >= 0")
    if lo is not None and hi is not None and lo > hi:
        raise UserError("min_price is greater than max_price")


def _run_paged(deps: Deps, params: dict, offset: int, end: int) -> tuple[int, list[dict]]:
    """Fetch only the 40-item API pages covering [offset, end), with a delay between them."""
    first = offset // API_PAGE_SIZE + 1
    last = -(-end // API_PAGE_SIZE)
    assert last - first + 1 <= MAX_API_PAGES_PER_CALL
    items: list[dict] = []
    total = 0
    for i, pg in enumerate(range(first, last + 1)):
        if i:
            time.sleep(deps.page_delay)
        r = deps.api.search(**params, page=pg)
        sr = r.get("searchResults") or {}
        got = sr.get("items") or []
        if pg == first:
            total = sr.get("itemCount") or 0
        items.extend(got)
        if len(got) < API_PAGE_SIZE or pg * API_PAGE_SIZE >= min(total, MAX_TOTAL_RECORDS):
            break
    start = offset - (first - 1) * API_PAGE_SIZE
    return total, items[start:start + (end - offset)]


def _prepare(deps: Deps, query, include, exclude, seller_ids, min_price, max_price, search_descriptions,
             exclude_keywords):
    _prices(min_price, max_price)
    include, exclude = list(include or []), list(exclude or [])
    for name, ids in (("include_category_ids", include), ("exclude_category_ids", exclude), ("seller_ids", seller_ids or [])):
        if len(ids) > 60 or any(not isinstance(i, int) or i <= 0 for i in ids):
            raise UserError(f"{name} must be at most 60 positive integers")
    cats = deps.catalog.categories() if (include or exclude) else {}
    plan = plan_categories(include, exclude, cats)
    blocker = keyword_blocker(env_blocked_keywords() + list(exclude_keywords or []))
    params = dict(search_text=(query or "").strip()[:200], category_ids=plan.api_ids, seller_ids=list(seller_ids or []),
                  low_price=min_price, high_price=max_price, search_descriptions=bool(search_descriptions),
                  now=deps.now())
    return plan, blocker, params


def _filter(raw: list[dict], plan, blocker):
    kept, d_cat, d_kw = [], 0, 0
    for it in raw:
        if plan.is_excluded(it):
            d_cat += 1
        elif blocker and blocker(it.get("title") or ""):
            d_kw += 1
        else:
            kept.append(it)
    return kept, d_cat, d_kw


def _with_seller(x: dict, sellers: dict) -> dict:
    s = sellers.get(x.get("seller_id"))
    return {**x, "seller": s["label"]} if s else x


# ------------------------------------------------------------------ tools
@_guard
def search_listings(deps: Deps, query: str = "", include_category_ids: list[int] | None = None,
                    exclude_category_ids: list[int] | None = None, seller_ids: list[int] | None = None,
                    min_price: float | None = None, max_price: float | None = None, buy_now_only: bool = False,
                    pickup: str = "any", search_descriptions: bool = False, exclude_keywords: list[str] | None = None,
                    sort: str = "ending_soonest", page: int = 1, page_size: int = 20) -> dict:
    offset, end = _paging(page, page_size)
    if sort not in SORTS:
        raise UserError(f'Unknown sort "{sort}"', "Use one of: " + ", ".join(SORTS))
    if pickup not in ("any", "pickup_only", "no_pickup"):
        raise UserError(f'Unknown pickup "{pickup}"', "Use any, pickup_only or no_pickup.")
    plan, blocker, params = _prepare(deps, query, include_category_ids, exclude_category_ids, seller_ids,
                                     min_price, max_price, search_descriptions, exclude_keywords)
    col, desc = SORTS[sort]
    total, raw = _run_paged(deps, {**params, "buy_now_only": bool(buy_now_only),
                                   "pickup_only": pickup == "pickup_only", "no_pickup_only": pickup == "no_pickup",
                                   "sort_column": col, "sort_descending": desc}, offset, end)
    kept, d_cat, d_kw = _filter(raw, plan, blocker)
    now = deps.now()
    sellers = deps.catalog.seller_map_safe()
    out = {
        "total": total,
        "capped_at_10000": total > MAX_TOTAL_RECORDS,
        "page": page, "page_size": page_size,
        "has_more": end < min(total, MAX_TOTAL_RECORDS),
        "returned": len(kept),
    }
    if d_cat or d_kw:
        out["dropped"] = {"excluded_category": d_cat, "blocked_keyword": d_kw}
    if plan.notes:
        out["notes"] = plan.notes
    out["items"] = [_with_seller(compact_item(it, now), sellers) for it in kept]
    return out


@_guard
def search_sold(deps: Deps, query: str = "", include_category_ids: list[int] | None = None,
                exclude_category_ids: list[int] | None = None, seller_ids: list[int] | None = None,
                min_price: float | None = None, max_price: float | None = None, search_descriptions: bool = False,
                exclude_keywords: list[str] | None = None, days_back: int = 30, include_unsold: bool = False,
                sort: str = "recently_ended", page: int = 1, page_size: int = 20) -> dict:
    offset, end = _paging(page, page_size)
    if not isinstance(days_back, int) or not 1 <= days_back <= 90:
        raise UserError("days_back must be 1..90", "The site keeps about 90 days of closed auctions.")
    if sort not in SOLD_SORTS:
        raise UserError(f'Unknown sort "{sort}"', "Use one of: " + ", ".join(SOLD_SORTS))
    plan, blocker, params = _prepare(deps, query, include_category_ids, exclude_category_ids, seller_ids,
                                     min_price, max_price, search_descriptions, exclude_keywords)
    col, desc = SOLD_SORTS[sort]
    total, raw = _run_paged(deps, {**params, "closed": True, "closed_days_back": days_back,
                                   "sort_column": col, "sort_descending": desc}, offset, end)
    kept, d_cat, d_kw = _filter(raw, plan, blocker)
    unsold = 0
    rows = []
    for it in kept:
        if include_unsold or (it.get("numBids") or 0) > 0:
            rows.append(it)
        else:
            unsold += 1
    sellers = deps.catalog.seller_map_safe()
    items = []
    for it in rows:
        items.append(_with_seller({
            "id": it.get("itemId"),
            "title": (it.get("title") or "").strip(),
            "final_price": r2(it.get("currentPrice")),
            "bids": it.get("numBids") or 0,
            "sold": (it.get("numBids") or 0) > 0,
            "ended": iso(parse_pacific(it.get("endTime"))),
            "category": it.get("catFullName") or it.get("categoryName") or "",
            "shipping": r2(it.get("shippingPrice")),
            "seller_id": it.get("sellerId"),
            "image": fix_image_url(it.get("imageURL")),
            "url": item_url(it.get("itemId")),
        }, sellers))
    prices = [x["final_price"] for x in items if x["sold"] and x["final_price"] is not None]
    stats = None
    if prices:
        stats = {"count": len(prices), "min": min(prices), "median": r2(statistics.median(prices)),
                 "mean": r2(statistics.fmean(prices)), "max": max(prices)}
    return {
        "total_closed": total,
        "capped_at_10000": total > MAX_TOTAL_RECORDS,
        "days_back": days_back, "page": page, "page_size": page_size,
        "has_more": end < min(total, MAX_TOTAL_RECORDS),
        "returned": len(items),
        "dropped": {"unsold_no_bids": unsold, "excluded_category": d_cat, "blocked_keyword": d_kw},
        "price_stats_this_page": stats,
        "notes": ["final_price is the closing high bid (shipping not included). total_closed counts unsold auctions too.",
                  *plan.notes],
        "items": items,
    }


@_guard
def get_listing(deps: Deps, item_id: int, description_max_chars: int = 3000, include_bid_history: bool = True,
                include_policies: bool = False) -> dict:
    if not isinstance(item_id, int) or item_id <= 0:
        raise UserError("item_id must be a positive integer", "Use the id from search results or the number in shopgoodwill.com/item/<id>.")
    max_chars = min(max(int(description_max_chars or 3000), 200), 20000)
    d = deps.api.item_detail(item_id)
    now = deps.now()
    start, end = parse_pacific(d.get("startTime")), parse_pacific(d.get("endTime"))
    ended = (d.get("isItemEndTimeExpire") in (True, "true") or (end is not None and end <= now)
             or (d.get("bidHistory") or {}).get("auctionClosed") is True)
    parts = str(d.get("categoryParentList") or "").split("|")
    cat_path = [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]
    server = d.get("imageServer") if isinstance(d.get("imageServer"), str) else ""
    images = []
    for s in str(d.get("imageUrlString") or "").split(";"):
        s = s.strip()
        if s:
            images.append(fix_image_url((server.rstrip("/") + "/" + s.replace("\\", "/").lstrip("/")) if server else s))
    desc, desc_trunc = truncate(html_to_text(d.get("description")), max_chars)
    buy_now = d.get("buyNowPrice") or 0
    out = {
        "id": d.get("itemId"),
        "title": (d.get("title") or "").strip(),
        "url": item_url(d.get("itemId")),
        "status": "ended" if ended else "active",
        "listing_type": "auction" if d.get("isAuction") else ("buy_now" if buy_now > 0 else "other"),
        "current_price": r2(d.get("currentPrice")),
        "starting_price": r2(d.get("startingPrice")),
        "next_minimum_bid": None if ended else r2(d.get("minimumBid")),
        "bid_increment": r2(d.get("bidIncrement")),
        "bids": d.get("numberOfBids") or 0,
    }
    if buy_now > 0:
        out["buy_now_price"] = r2(buy_now)
    out.update({
        "reserve": {"has_reserve": True, "met": bool(d.get("isReserveMet"))} if d.get("isItemResearve") else {"has_reserve": False},
        "quantity": d.get("quantity") or 1,
        "start_time": iso(start), "end_time": iso(end), "time_left": time_left(end, now),
        "category": {"path": " > ".join(n for _, n in cat_path), "ids": [int(i) for i, _ in cat_path if i.isdigit()]},
        "seller": {"id": d.get("sellerId"), "name": d.get("sellerCompanyName"),
                   "location": ", ".join(x for x in (d.get("pickupCity"), d.get("pickupState")) if x) or None},
        "shipping": {
            "carrier": d.get("sellerShipperName"), "price": r2(d.get("shippingPrice")),
            "handling": r2(d.get("handlingPrice")), "calculated_at_checkout": bool(d.get("allowShippingCalculation")),
            "weight": d.get("weight"), "display_weight": d.get("displayWeight"),
            "combined_shipping": d.get("noCombineShipping") is False,
            "international": not d.get("noInternationalShippingMessage"),
        },
        "pickup": {"allowed": d.get("sellerAllowPickup") in (True, "true"),
                   "pickup_only": bool(d.get("pickupOnly") or d.get("storePickupOnly")),
                   **({"hours": d["pickupHours"]} if d.get("pickupHours") else {})},
        "description": desc,
    })
    if desc_trunc:
        out["description_truncated"] = True
    out["images"] = images
    if include_bid_history:
        bids = (d.get("bidHistory") or {}).get("bidSummary") or []
        out["bid_history"] = [
            {"bidder": b.get("bidderName"), "amount": r2(b.get("amount")),
             "time": iso(parse_pacific(b.get("time"))) or b.get("time"), **({"buy_now": True} if b.get("buyNow") else {})}
            for b in bids[:25]
        ]
        if len(bids) > 25:
            out["bid_history_truncated"] = len(bids)
    if include_policies:
        out["policies"] = {
            "shipping": truncate(html_to_text(d.get("shippingPolicy")), 1500)[0],
            "pickup": truncate(html_to_text(d.get("pickupPolicy")), 1500)[0],
            "seller_notes": truncate(html_to_text(d.get("sellerItemProfile")), 1500)[0],
        }
    return out


CAT_NOTE = ("Only two levels are listed. Third-level categories (e.g. 103 Purses) exist; find their IDs via "
            "category_id in search results. Any ID works in include/exclude.")


@_guard
def list_categories(deps: Deps, name: str = "", parent_id: int | None = None) -> dict:
    cats = list(deps.catalog.categories().values())
    if parent_id is not None:
        parent = next((c for c in cats if c.id == parent_id), None)
        if not parent:
            raise UserError(f"Unknown category {parent_id}", "Call with no arguments to see top-level IDs.")
        return {"parent": {"id": parent.id, "name": parent.name, "path": " > ".join(parent.path)},
                "children": [{"id": c.id, "name": c.name} for c in cats if c.parent_id == parent.id], "note": CAT_NOTE}
    q = (name or "").strip().lower()
    if q:
        hits = [c for c in cats if q in c.name.lower() or q in " > ".join(c.path).lower()]
        out = {"matches": [{"id": c.id, "name": c.name, "level": c.level, "path": " > ".join(c.path)} for c in hits[:60]]}
        if len(hits) > 60:
            out["truncated"] = len(hits)
        out["note"] = CAT_NOTE
        return out
    return {"categories": [{"id": t.id, "name": t.name,
                            "children": [f"{c.id}:{c.name}" for c in cats if c.parent_id == t.id]}
                           for t in cats if t.level == 1], "note": CAT_NOTE}


@_guard
def get_sellers(deps: Deps, query: str = "", state: str = "") -> dict:
    sellers = list(deps.catalog.seller_map().values())
    if state:
        st = state.strip().upper()
        sellers = [s for s in sellers if s["state"].upper() == st]
    q = (query or "").strip().lower()
    if q:
        sellers = [s for s in sellers if q in f"{s['state']} {s['city']} {s['name']}".lower()]
    sellers.sort(key=lambda s: (s["state"], s["city"]))
    return {"count": len(sellers),
            "sellers": [{k: s[k] for k in ("seller_id", "state", "city", "name")} for s in sellers],
            "note": "Pass seller_id values as seller_ids to the search tools."}


# ------------------------------------------------------------------ health
def health() -> str:
    if DEPS.last_ok is None:
        return "api=unused"
    return f"api_last_ok={int(time.time() - DEPS.last_ok)}s_ago"


def status() -> dict:
    age = DEPS.catalog.cats.age()
    return {"server": "shopgoodwill-mcp", "started": STARTED, "health": health(),
            "last_api_error": DEPS.last_error,
            "category_cache_age_s": None if age is None else int(age),
            "blocked_keywords": env_blocked_keywords()}
