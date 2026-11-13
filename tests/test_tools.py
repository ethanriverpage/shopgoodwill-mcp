"""Unit tests for app/sgw.py + app/tools.py against recorded API responses (no network).

Run in the image (the host has no venv):
  docker run --rm -v ~/shopgoodwill-mcp:/w:ro -w /w shopgoodwill-mcp:local python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import sgw  # noqa: E402
import tools  # noqa: E402
from sgw import Api, ApiError, Catalog, Transport  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
NOW = datetime(2026, 11, 11, 21, 24, tzinfo=timezone.utc)  # 13:24 PST


def fx(name: str):
    return json.loads((FIX / name).read_text())


class FixtureTransport(Transport):
    def __init__(self, search=None, detail=None):
        self.calls: list[tuple[str, dict | None]] = []
        self._search, self._detail = search, detail

    def get_json(self, path):
        self.calls.append((path, None))
        if path.startswith("/ItemDetail/GetItemDetailModelByItemId/"):
            return self._detail(path) if self._detail else fx("item-detail.json")
        if path.startswith("/Category/GetAllCategoriesByPageType"):
            return fx("categories.json")
        if path == "/Search/GetActiveLocation":
            return fx("locations.json")
        raise AssertionError("unexpected GET " + path)

    def post_json(self, path, body):
        self.calls.append((path, body))
        assert path == "/Search/ItemListing"
        if self._search:
            return self._search(body)
        return fx("closed-pyrex.json") if body["searchClosedAuctions"] == "true" else fx("search-lamp.json")

    def bodies(self):
        return [b for _, b in self.calls if b is not None]


def deps(t: Transport) -> tools.Deps:
    api = Api(t)
    return tools.Deps(api, Catalog(api), now=lambda: NOW, page_delay=0)


def synthetic(total: int) -> FixtureTransport:
    base = fx("search-lamp.json")["searchResults"]["items"][0]

    def search(body):
        start = (int(body["page"]) - 1) * 40
        n = max(0, min(40, total - start))
        return {"searchResults": {"itemCount": total, "items": [{**base, "itemId": start + i + 1} for i in range(n)]},
                "maxTotalRecords": 10000}

    return FixtureTransport(search=search)


class BodyAndFormat(unittest.TestCase):
    def test_body_quirks(self):
        b = sgw.build_search_body(search_text="lamp", category_ids=[195, 4], page=3, now=NOW)
        self.assertEqual(b["selectedCategoryIds"], "195,4")
        self.assertEqual(b["page"], "3")
        self.assertEqual(b["pageSize"], "40")
        self.assertEqual(b["searchBuyNowOnly"], "", "any non-empty value enables the filter")
        self.assertEqual(b["closedAuctionEndingDate"], "11/11/2026")
        self.assertEqual(b["lowPrice"], "0")
        self.assertEqual(sgw.build_search_body(buy_now_only=True)["searchBuyNowOnly"], "true")
        self.assertEqual(sgw.build_search_body(low_price=12.5)["lowPrice"], "12.5")
        with self.assertRaises(ApiError):
            sgw.build_search_body(page=251)

    def test_pacific(self):
        self.assertEqual(sgw.iso(sgw.parse_pacific("2026-11-11T13:31:53")), "2026-11-11T13:31:53-08:00")
        self.assertEqual(sgw.iso(sgw.parse_pacific("2026-07-01T12:00:00.473")), "2026-07-01T12:00:00-07:00")
        self.assertEqual(sgw.parse_pacific("2026-11-11T13:31:53").astimezone(timezone.utc).hour, 21)
        self.assertIsNone(sgw.parse_pacific("garbage"))

    def test_time_left(self):
        n = datetime(2026, 1, 1, tzinfo=timezone.utc)
        f = lambda **kw: n.replace(**kw)  # noqa: E731
        self.assertEqual(sgw.time_left(f(minute=7, second=36), n), "7m 36s")
        self.assertEqual(sgw.time_left(f(hour=5, minute=10), n), "5h 10m")
        self.assertEqual(sgw.time_left(f(day=3, hour=3), n), "2d 3h")
        self.assertEqual(sgw.time_left(datetime(2025, 12, 31, tzinfo=timezone.utc), n), "ended")

    def test_image_and_html(self):
        self.assertEqual(sgw.fix_image_url("https://x.net/production/363\\Items\\a.jpeg"), "https://x.net/production/363/Items/a.jpeg")
        self.assertEqual(sgw.fix_image_url("363\\Items\\x.jpg"), sgw.IMAGE_BASE + "363/Items/x.jpg")
        self.assertEqual(sgw.html_to_text("<p>A &amp; B</p><ul><li>one</li><li>two&nbsp;x</li></ul><script>bad()</script>"),
                         "A & B\n\n• one\n• two x")

    def test_keyword_blocker(self):
        b = sgw.keyword_blocker(["lamp", "lot of"])
        self.assertEqual(b("Vintage Brass LAMP shade"), "lamp")
        self.assertIsNone(b("C-clamp set"))
        self.assertEqual(b("Big Lot Of Books"), "lot of")
        self.assertIsNone(sgw.keyword_blocker([" ", ""]))


class SearchListings(unittest.TestCase):
    def test_compact_output(self):
        t = FixtureTransport()
        r = tools.search_listings(query="lamp", page_size=5, deps=deps(t))
        self.assertEqual(r["total"], fx("search-lamp.json")["searchResults"]["itemCount"])
        self.assertFalse(r["capped_at_10000"])
        self.assertEqual(len(r["items"]), 5)
        it = r["items"][0]
        self.assertRegex(it["url"], r"^https://shopgoodwill\.com/item/\d+$")
        self.assertRegex(it["end_time"], r"-0[78]:00$")
        self.assertNotIn("\\", it["image"])
        self.assertIn(">", it["category"])
        self.assertIn("seller", it)
        txt = json.dumps(r)
        self.assertNotIn("categoryListModel", txt)
        self.assertLess(len(txt), 6000)
        self.assertEqual(len(t.bodies()), 1)

    def test_paging_and_cap(self):
        t = synthetic(25_000)
        r = tools.search_listings(page=3, page_size=30, deps=deps(t))  # results 61..90 -> API pages 2, 3
        self.assertEqual([x["id"] for x in r["items"]], list(range(61, 91)))
        self.assertEqual([b["page"] for b in t.bodies()], ["2", "3"])
        self.assertTrue(r["capped_at_10000"])
        self.assertTrue(r["has_more"])
        last = tools.search_listings(page=100, page_size=100, deps=deps(synthetic(25_000)))
        self.assertEqual(len(last["items"]), 100)
        self.assertFalse(last["has_more"])
        self.assertIn("10,000", tools.search_listings(page=101, page_size=100, deps=deps(t))["error"])
        self.assertIn("page_size", tools.search_listings(page_size=101, deps=deps(t))["error"])

    def test_paging_stops_at_end(self):
        t = synthetic(45)
        r = tools.search_listings(page_size=100, deps=deps(t))
        self.assertEqual(len(r["items"]), 45)
        self.assertFalse(r["has_more"])
        self.assertEqual(len(t.bodies()), 2)

    def test_exclude_top_level(self):
        t = FixtureTransport()
        r = tools.search_listings(query="lamp", exclude_category_ids=[99], deps=deps(t))
        sent = [int(x) for x in t.bodies()[0]["selectedCategoryIds"].split(",")]
        self.assertEqual(len(sent), 28)
        self.assertNotIn(99, sent)
        self.assertNotIn("notes", r)

    def test_exclude_subcategory(self):
        t = FixtureTransport()
        r = tools.search_listings(query="lamp", include_category_ids=[195], exclude_category_ids=[197], deps=deps(t))
        self.assertEqual(t.bodies()[0]["selectedCategoryIds"], "195")
        self.assertTrue(all(not x["category"].startswith("For The Home > Home Decor") for x in r["items"]))
        n = sum(1 for x in fx("search-lamp.json")["searchResults"]["items"] if x["catFullName"].startswith("For The Home > Home Decor"))
        self.assertEqual(r.get("dropped", {}).get("excluded_category", 0), n)
        self.assertTrue(any("over-counts" in s for s in r["notes"]))

    def test_keywords_and_env_blocklist(self):
        t = FixtureTransport()
        r = tools.search_listings(query="lamp", exclude_keywords=["lamp"], deps=deps(t))
        self.assertTrue(all("lamp" not in x["title"].lower().split() for x in r["items"]))
        self.assertGreater(r["dropped"]["blocked_keyword"], 0)
        os.environ["SGW_BLOCKED_KEYWORDS"] = "lamp"
        try:
            r2 = tools.search_listings(query="lamp", deps=deps(t))
            self.assertEqual(r2["dropped"]["blocked_keyword"], r["dropped"]["blocked_keyword"])
        finally:
            del os.environ["SGW_BLOCKED_KEYWORDS"]

    def test_filters_map_to_body(self):
        t = FixtureTransport()
        tools.search_listings(buy_now_only=True, pickup="no_pickup", sort="highest_price", min_price=5, max_price=50,
                              seller_ids=[363, 2], deps=deps(t))
        b = t.bodies()[0]
        self.assertEqual((b["searchBuyNowOnly"], b["searchNoPickupOnly"], b["searchPickupOnly"]), ("true", "true", "false"))
        self.assertEqual((b["sortColumn"], b["sortDescending"]), ("4", "true"))
        self.assertEqual((b["lowPrice"], b["highPrice"], b["selectedSellerIds"]), ("5", "50", "363,2"))
        self.assertIn("greater", tools.search_listings(min_price=10, max_price=5, deps=deps(t))["error"])
        self.assertIn("error", tools.search_listings(sort="random", deps=deps(t)))


class Others(unittest.TestCase):
    def test_search_sold(self):
        t = FixtureTransport()
        r = tools.search_sold(query="pyrex", days_back=30, deps=deps(t))
        b = t.bodies()[0]
        self.assertEqual((b["searchClosedAuctions"], b["closedAuctionDaysBack"]), ("true", "30"))
        self.assertTrue(all(x["sold"] and x["bids"] > 0 for x in r["items"]))
        raw = fx("closed-pyrex.json")["searchResults"]["items"]
        self.assertEqual(r["dropped"]["unsold_no_bids"], sum(1 for x in raw if x["numBids"] == 0))
        if r["items"]:
            self.assertEqual(r["price_stats_this_page"]["count"], len(r["items"]))
        self.assertEqual(len(tools.search_sold(query="pyrex", include_unsold=True, deps=deps(t))["items"]), len(raw))
        self.assertIn("1..90", tools.search_sold(days_back=365, deps=deps(t))["error"])

    def test_get_listing(self):
        raw = fx("item-detail.json")
        r = tools.get_listing(raw["itemId"], deps=deps(FixtureTransport()))
        self.assertEqual(r["url"], f"https://shopgoodwill.com/item/{raw['itemId']}")
        self.assertTrue(r["images"] and all(u.startswith("https://") and "\\" not in u for u in r["images"]))
        self.assertNotRegex(r["description"], r"<[a-z]")
        self.assertIn(">", r["category"]["path"])
        self.assertIsInstance(r["bid_history"], list)
        self.assertRegex(r["end_time"], r"-0[78]:00$")
        self.assertNotIn("policies", r)
        p = tools.get_listing(raw["itemId"], include_policies=True, include_bid_history=False, deps=deps(FixtureTransport()))
        self.assertTrue(p["policies"]["shipping"])
        self.assertNotIn("bid_history", p)
        self.assertLess(len(json.dumps(r)), 12000)

    def test_get_listing_404(self):
        def nf(path):
            raise ApiError("Not found (HTTP 404)", 404)
        r = tools.get_listing(1, deps=deps(FixtureTransport(detail=nf)))
        self.assertIn("Item 1 not found", r["error"])
        self.assertIn("hint", r)
        self.assertIn("error", tools.get_listing(-5, deps=deps(FixtureTransport())))

    def test_categories(self):
        t = FixtureTransport()
        d = deps(t)
        a = tools.list_categories(deps=d)
        self.assertEqual(len(a["categories"]), 29)
        self.assertIn("197:Home Decor", next(c for c in a["categories"] if c["id"] == 195)["children"])
        m = tools.list_categories(name="women", deps=d)
        self.assertTrue(any(x["id"] == 27 and x["path"] == "Clothing > Women's Clothing" for x in m["matches"]))
        self.assertTrue(any(x["id"] == 28 for x in tools.list_categories(parent_id=10, deps=d)["children"]))
        self.assertIn("Unknown category", tools.list_categories(parent_id=999999, deps=d)["error"])
        self.assertEqual(sum(1 for p, _ in t.calls if p.startswith("/Category")), 1, "tree is cached")

    def test_sellers(self):
        r = tools.get_sellers(state="ok", deps=deps(FixtureTransport()))
        self.assertTrue(any(s["seller_id"] == 363 and s["city"] == "Oklahoma City" and s["name"] == "Goodwill Central Oklahoma"
                            for s in r["sellers"]))
        self.assertTrue(all(s["state"] == "OK" for s in r["sellers"]))
        self.assertTrue(any(s["seller_id"] == 2 for s in tools.get_sellers(query="orange county", deps=deps(FixtureTransport()))["sellers"]))


if __name__ == "__main__":
    unittest.main()
