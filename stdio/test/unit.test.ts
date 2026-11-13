import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { ApiError, ShopGoodwillApi, buildSearchBody, type Transport } from "../src/api.js";
import { Catalog, keywordBlocker } from "../src/catalog.js";
import { fixImageUrl, htmlToText, parsePacific, timeLeft } from "../src/format.js";
import { buildServer } from "../src/index.js";
import { getListing, getSellers, listCategories, searchListings, searchSold, type ToolDeps } from "../src/tools.js";

const FIX = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "test", "fixtures");
const fx = (n: string) => JSON.parse(readFileSync(join(FIX, n), "utf8"));
const NOW = new Date("2026-11-11T21:24:00Z"); // 13:24 PST

interface Call {
  path: string;
  body?: any;
}

function fixtureTransport(over: Partial<Record<string, (body?: any) => unknown>> = {}) {
  const calls: Call[] = [];
  const t: Transport = {
    async getJson(path) {
      calls.push({ path });
      if (over[path]) return over[path]!();
      if (path.startsWith("/ItemDetail/GetItemDetailModelByItemId/")) return fx("item-detail.json");
      if (path.startsWith("/Category/GetAllCategoriesByPageType")) return fx("categories.json");
      if (path === "/Search/GetActiveLocation") return fx("locations.json");
      throw new Error("unexpected GET " + path);
    },
    async postJson(path, body: any) {
      calls.push({ path, body });
      if (over[path]) return over[path]!(body);
      if (path === "/Search/ItemListing") return body.searchClosedAuctions === "true" ? fx("closed-pyrex.json") : fx("search-lamp.json");
      throw new Error("unexpected POST " + path);
    },
  };
  return { t, calls };
}

function deps(t: Transport): ToolDeps {
  const api = new ShopGoodwillApi(t);
  return { api, catalog: new Catalog(api), now: () => NOW, pageDelayMs: 0 };
}

// ---------- body building ----------

test("buildSearchBody: string fields and quirks", () => {
  const b = buildSearchBody({ searchText: "lamp", selectedCategoryIds: [195, 4], page: 3, now: NOW });
  assert.equal(b.selectedCategoryIds, "195,4");
  assert.equal(b.page, "3");
  assert.equal(b.pageSize, "40");
  assert.equal(b.searchBuyNowOnly, "", "must be empty: any non-empty string enables the filter");
  assert.equal(b.closedAuctionEndingDate, "11/11/2026");
  assert.equal(b.categoryId, 0);
  assert.equal(buildSearchBody({ buyNowOnly: true }).searchBuyNowOnly, "true");
  assert.throws(() => buildSearchBody({ page: 251 }), ApiError);
});

// ---------- formatting ----------

test("parsePacific handles PST, PDT and fractional seconds", () => {
  const w = parsePacific("2026-11-11T13:31:53")!;
  assert.equal(w.iso, "2026-11-11T13:31:53-08:00");
  assert.equal(w.date.toISOString(), "2026-11-11T21:31:53.000Z");
  assert.equal(parsePacific("2026-07-01T12:00:00.473")!.iso, "2026-07-01T12:00:00-07:00");
  assert.equal(parsePacific(""), null);
  assert.equal(parsePacific("garbage"), null);
});

test("timeLeft formats", () => {
  const now = new Date("2026-01-01T00:00:00Z");
  assert.equal(timeLeft(new Date("2026-01-01T00:07:36Z"), now), "7m 36s");
  assert.equal(timeLeft(new Date("2026-01-01T05:10:00Z"), now), "5h 10m");
  assert.equal(timeLeft(new Date("2026-01-03T03:00:00Z"), now), "2d 3h");
  assert.equal(timeLeft(new Date("2025-12-31T00:00:00Z"), now), "ended");
});

test("fixImageUrl swaps backslashes and adds the CDN base", () => {
  assert.equal(
    fixImageUrl("https://shopgoodwillimages.azureedge.net/production/363\\Items\\2026-11-06\\a.jpeg"),
    "https://shopgoodwillimages.azureedge.net/production/363/Items/2026-11-06/a.jpeg",
  );
  assert.equal(fixImageUrl("363\\Items\\x.jpg"), "https://shopgoodwillimages.azureedge.net/production/363/Items/x.jpg");
});

test("htmlToText strips tags and decodes entities", () => {
  assert.equal(htmlToText('<p>A &amp; B</p><ul><li>one</li><li>two&nbsp;x</li></ul><script>bad()</script>'), "A & B\n\n• one\n• two x");
});

test("keywordBlocker matches whole words only", () => {
  const b = keywordBlocker(["lamp", "lot of"])!;
  assert.equal(b("Vintage Brass LAMP shade"), "lamp");
  assert.equal(b("C-clamp set"), null);
  assert.equal(b("Big Lot Of Books"), "lot of");
  assert.equal(keywordBlocker([" ", ""]), null);
});

// ---------- search_listings ----------

test("search_listings returns compact items, never raw blobs", async () => {
  const { t, calls } = fixtureTransport();
  const r = await searchListings(deps(t), { query: "lamp", page_size: 5 });
  assert.equal(r.total, fx("search-lamp.json").searchResults.itemCount);
  assert.equal(r.capped_at_10000, false);
  assert.equal(r.items.length, 5);
  const it = r.items[0]!;
  assert.match(it.url, /^https:\/\/shopgoodwill\.com\/item\/\d+$/);
  assert.match(it.end_time!, /[+-]0[78]:00$/);
  assert.ok(!it.image!.includes("\\"));
  assert.ok(it.category.includes(">"));
  assert.ok((it as any).seller, "seller label from GetActiveLocation");
  const json = JSON.stringify(r);
  assert.ok(!json.includes("categoryListModel") && !json.includes("featuredItems"));
  assert.ok(json.length < 6000, `output too large: ${json.length}`);
  assert.equal(calls.filter((c) => c.path === "/Search/ItemListing").length, 1);
});

/** Fake API: `total` sequential items, 40 per page, like the real paging. */
function syntheticTransport(total: number) {
  const base = fx("search-lamp.json").searchResults.items[0];
  return fixtureTransport({
    "/Search/ItemListing": (body: any) => {
      const p = Number(body.page);
      const start = (p - 1) * 40;
      const n = Math.max(0, Math.min(40, total - start));
      return {
        searchResults: { itemCount: total, items: Array.from({ length: n }, (_, i) => ({ ...base, itemId: start + i + 1 })) },
        maxTotalRecords: 10000,
      };
    },
  });
}

test("paging spans API pages and respects the 10,000 cap", async () => {
  const { t, calls } = syntheticTransport(25_000);
  const r = await searchListings(deps(t), { page: 3, page_size: 30 }); // results 61..90 → API pages 2,3
  assert.deepEqual(r.items.map((x) => x.id), Array.from({ length: 30 }, (_, i) => 61 + i));
  assert.deepEqual(calls.filter((c) => c.body).map((c) => c.body.page), ["2", "3"]);
  assert.equal(r.capped_at_10000, true);
  assert.equal(r.has_more, true);

  const last = await searchListings(deps(syntheticTransport(25_000).t), { page: 100, page_size: 100 });
  assert.equal(last.items.length, 100);
  assert.equal(last.has_more, false);

  await assert.rejects(searchListings(deps(t), { page: 101, page_size: 100 }), /10,000-result cap/);
  await assert.rejects(searchListings(deps(t), { page_size: 101 }), /page_size/);
});

test("paging stops at the real end of results", async () => {
  const { t, calls } = syntheticTransport(45);
  const r = await searchListings(deps(t), { page: 1, page_size: 100 });
  assert.equal(r.items.length, 45);
  assert.equal(r.has_more, false);
  assert.equal(calls.filter((c) => c.body).length, 2);
});

test("excluding a top-level category sends all other top-level IDs", async () => {
  const { t, calls } = fixtureTransport();
  const r = await searchListings(deps(t), { query: "lamp", exclude_category_ids: [99] });
  const sent = calls.find((c) => c.body)!.body.selectedCategoryIds.split(",").map(Number);
  assert.equal(sent.length, 28);
  assert.ok(!sent.includes(99));
  assert.ok(sent.includes(195));
  assert.equal(r.notes, undefined, "no post-filter needed");
});

test("excluding a subcategory keeps the parent and filters by path", async () => {
  const { t, calls } = fixtureTransport();
  const r = await searchListings(deps(t), { query: "lamp", include_category_ids: [195], exclude_category_ids: [197] });
  assert.equal(calls.find((c) => c.body)!.body.selectedCategoryIds, "195");
  assert.ok(r.items.every((x) => !x.category.startsWith("For The Home > Home Decor")));
  const homeDecor = fx("search-lamp.json").searchResults.items.filter((x: any) => x.catFullName.startsWith("For The Home > Home Decor")).length;
  assert.equal(r.dropped?.excluded_category ?? 0, homeDecor); // fixture has 8 items, all within page_size 20
  assert.ok(r.notes?.some((n) => n.includes("over-counts")));
});

test("exclude_keywords drops matching titles", async () => {
  const { t } = fixtureTransport();
  const r = await searchListings(deps(t), { query: "lamp", exclude_keywords: ["lamp"] });
  assert.ok(r.items.every((x) => !/\blamp\b/i.test(x.title)));
  assert.ok((r.dropped?.blocked_keyword ?? 0) > 0);
});

test("filters map to API fields", async () => {
  const { t, calls } = fixtureTransport();
  await searchListings(deps(t), {
    buy_now_only: true, pickup: "no_pickup", sort: "highest_price", min_price: 5, max_price: 50, seller_ids: [363, 2],
  });
  const b = calls.find((c) => c.body)!.body;
  assert.equal(b.searchBuyNowOnly, "true");
  assert.equal(b.searchNoPickupOnly, "true");
  assert.equal(b.searchPickupOnly, "false");
  assert.equal(b.sortColumn, "4");
  assert.equal(b.sortDescending, "true");
  assert.equal(b.lowPrice, "5");
  assert.equal(b.highPrice, "50");
  assert.equal(b.selectedSellerIds, "363,2");
  await assert.rejects(searchListings(deps(t), { min_price: 10, max_price: 5 }), /greater than/);
});

// ---------- search_sold ----------

test("search_sold keeps sold items and computes stats", async () => {
  const { t, calls } = fixtureTransport();
  const r = await searchSold(deps(t), { query: "pyrex", days_back: 30 });
  const b = calls.find((c) => c.body)!.body;
  assert.equal(b.searchClosedAuctions, "true");
  assert.equal(b.closedAuctionDaysBack, "30");
  assert.ok(r.items.every((x) => x.sold && x.bids > 0));
  const raw = fx("closed-pyrex.json").searchResults.items;
  assert.equal(r.dropped.unsold_no_bids, raw.slice(0, 20).filter((x: any) => x.numBids === 0).length);
  if (r.items.length) assert.equal(r.price_stats_this_page!.count, r.items.length);
  const all = await searchSold(deps(t), { query: "pyrex", include_unsold: true });
  assert.equal(all.items.length, raw.length);
  await assert.rejects(searchSold(deps(t), { days_back: 365 }), /1\.\.90/);
});

// ---------- get_listing ----------

test("get_listing summarises the detail model", async () => {
  const { t } = fixtureTransport();
  const raw = fx("item-detail.json");
  const r: any = await getListing(deps(t), { item_id: raw.itemId });
  assert.equal(r.id, raw.itemId);
  assert.equal(r.url, `https://shopgoodwill.com/item/${raw.itemId}`);
  assert.ok(r.images.length >= 1);
  assert.ok(r.images.every((u: string) => u.startsWith("https://") && !u.includes("\\")));
  assert.ok(!/<[a-z]/i.test(r.description));
  assert.ok(r.category.path.includes(">"));
  assert.ok(Array.isArray(r.bid_history));
  assert.match(r.end_time, /[+-]0[78]:00$/);
  assert.equal(r.policies, undefined);
  const withPol: any = await getListing(deps(t), { item_id: raw.itemId, include_policies: true, include_bid_history: false });
  assert.ok(withPol.policies.shipping.length > 0);
  assert.equal(withPol.bid_history, undefined);
  assert.ok(JSON.stringify(r).length < 12000);
});

test("get_listing 404 gives a clear error", async () => {
  const t: Transport = {
    getJson: async () => {
      throw new ApiError("Not found (HTTP 404)", 404);
    },
    postJson: async () => ({}),
  };
  await assert.rejects(getListing(deps(t), { item_id: 1 }), /Item 1 not found/);
});

// ---------- categories & sellers ----------

test("list_categories: tree, name filter, parent", async () => {
  const { t, calls } = fixtureTransport();
  const d = deps(t);
  const all: any = await listCategories(d, {});
  assert.equal(all.categories.length, 29);
  assert.ok(all.categories.find((c: any) => c.id === 195).children.includes("197:Home Decor"));
  const m: any = await listCategories(d, { name: "women" });
  assert.ok(m.matches.some((x: any) => x.id === 27 && x.path === "Clothing > Women's Clothing"));
  const p: any = await listCategories(d, { parent_id: 10 });
  assert.ok(p.children.some((x: any) => x.id === 28));
  await assert.rejects(listCategories(d, { parent_id: 999999 }), /Unknown category/);
  assert.equal(calls.filter((c) => c.path.startsWith("/Category")).length, 1, "tree is cached");
});

test("get_sellers maps IDs to stores", async () => {
  const { t } = fixtureTransport();
  const r = await getSellers(deps(t), { state: "ok" });
  assert.ok(r.sellers.some((s) => s.seller_id === 363 && s.city === "Oklahoma City" && s.name === "Goodwill Central Oklahoma"));
  assert.ok(r.sellers.every((s) => s.state === "OK"));
  const q = await getSellers(deps(t), { query: "orange county" });
  assert.ok(q.sellers.some((s) => s.seller_id === 2));
});

// ---------- MCP wiring ----------

test("MCP server exposes 5 read-only tools and returns errors as isError", async () => {
  const notFound: Transport = {
    getJson: async (p) => {
      if (p.startsWith("/ItemDetail")) throw new ApiError("Not found (HTTP 404)", 404);
      return fixtureTransport().t.getJson(p);
    },
    postJson: (p, b) => fixtureTransport().t.postJson(p, b),
  };
  const server = buildServer(deps(notFound));
  const [a, b] = InMemoryTransport.createLinkedPair();
  const client = new Client({ name: "test", version: "0" });
  await Promise.all([server.connect(a), client.connect(b)]);

  const { tools } = await client.listTools();
  assert.deepEqual(tools.map((x) => x.name).sort(), ["get_listing", "get_sellers", "list_categories", "search_listings", "search_sold"]);
  assert.ok(tools.every((x) => x.annotations?.readOnlyHint === true && x.annotations?.destructiveHint === false));
  assert.ok(!tools.some((x) => /bid|buy(?!_now)|login|favorite|watch/i.test(x.name)));

  const err: any = await client.callTool({ name: "get_listing", arguments: { item_id: 1 } });
  assert.equal(err.isError, true);
  const body = JSON.parse(err.content[0].text);
  assert.match(body.error, /not found/);
  assert.ok(body.hint);

  const bad: any = await client.callTool({ name: "search_listings", arguments: { page_size: 500 } });
  assert.equal(bad.isError, true);

  const okRes: any = await client.callTool({ name: "search_listings", arguments: { query: "lamp", page_size: 3 } });
  assert.equal(JSON.parse(okRes.content[0].text).items.length, 3);
  await client.close();
});
