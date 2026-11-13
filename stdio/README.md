# shopgoodwill-mcp (local stdio version)

> The remote, OAuth-protected version for every Claude surface lives in `../app/`; see [../README.md](../README.md).
> Not affiliated with or endorsed by Goodwill Industries or ShopGoodwill.
> Fixtures are shared in `../tests/fixtures/` (symlinked as `test/fixtures`).

A **read-only** MCP server (TypeScript, `@modelcontextprotocol/sdk`, stdio) for searching and browsing
[ShopGoodwill.com](https://shopgoodwill.com) listings and closed-auction prices.

It cannot log in, bid, buy, favorite or change anything. It only calls the public, unauthenticated
search/detail/category/location endpoints of `https://buyerapi.shopgoodwill.com/api`, sends no cookies
or auth, and its only identifying header is `User-Agent: shopgoodwill-mcp/0.1`.

## Tools

| Tool | What it does |
|---|---|
| `search_listings` | Active listings. Filters: `query`, `include_category_ids`, `exclude_category_ids`, `seller_ids`, `min_price`/`max_price`, `buy_now_only`, `pickup` (`any`/`pickup_only`/`no_pickup`), `search_descriptions`, `exclude_keywords`, `sort`, `page`, `page_size` (1–100, default 20). Returns `total`, `capped_at_10000`, `has_more` and compact items (id, title, price, bids, buy_now_price, end_time, time_left, category path, shipping, seller, image, url). |
| `get_listing` | Full detail for one item ID: prices, next minimum bid, reserve, times, category, seller and pickup location, shipping info, plain-text description, every image URL, public bid history (names masked by the site). Optional policy text. |
| `list_categories` | The category tree (29 top-level, 2 levels), a name search, or the children of one parent. Cached 24 h. |
| `search_sold` | Closed auctions from the last 1–90 days with final prices. Unsold (0-bid) auctions are dropped unless `include_unsold`. Adds min/median/mean/max for the page. |
| `get_sellers` | Goodwill stores (seller_id → state, city, organization), filterable by state or text. Cached 24 h. |

`sort` for `search_listings`: `ending_soonest` (default), `newly_listed`, `most_bids`, `least_bids`,
`lowest_price`, `highest_price`, `title_az`, `title_za`. For `search_sold`: `recently_ended` (default),
`oldest_first`, `highest_price`, `lowest_price`, `most_bids`.

Set `SGW_BLOCKED_KEYWORDS="lot of,parts only,untested"` in the server's environment to always drop items
whose titles contain those words (whole-word, case-insensitive). The per-call `exclude_keywords` adds to it.

## Setup

Needs Node 20 or newer.

```bash
cd shopgoodwill-mcp/stdio
npm install
npm run build        # → dist/src/index.js
npm test             # unit tests against recorded responses (no network)
npm run live         # optional: one real call per tool through stdio
```

### Claude Code

```bash
claude mcp add --scope user shopgoodwill -- node /ABSOLUTE/PATH/shopgoodwill-mcp/stdio/dist/src/index.js
```

### Claude Desktop (or any `mcpServers` config, e.g. a project `.mcp.json`)

`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS,
`%APPDATA%\Claude\claude_desktop_config.json` on Windows:

```json
{
  "mcpServers": {
    "shopgoodwill": {
      "command": "node",
      "args": ["/ABSOLUTE/PATH/shopgoodwill-mcp/stdio/dist/src/index.js"],
      "env": { "SGW_BLOCKED_KEYWORDS": "" }
    }
  }
}
```

Restart Claude Desktop after editing. The tools appear under the `shopgoodwill` server.

## How the API behaves (verified live, Nov 2026)

- **No auth, no browser headers.** Plain `fetch`/`curl` works without `Origin`, `Referer`, cookies or a browser User-Agent.
- **Search:** `POST /api/Search/ItemListing` with the site's full body (mostly strings; see `buildSearchBody` in `src/api.ts`).
  - **`pageSize` is ignored.** The API always returns 40 items. The server's `page_size` is applied client-side and only fetches the 40-item API pages that cover it (at most 4 per call, 350 ms apart).
  - **10,000-result cap:** results past 10,000 aren't reliable (the API returns *something* for page 1000, but it isn't the next slice). Calls that would start past result 10,000 are refused with a hint to narrow the search.
  - **Categories:** `selectedCategoryIds: "1,99,4"` is a union and works for any level, third-level IDs included. A lone `categoryId` does **not** filter, so the server always uses `selectedCategoryIds`.
  - **`searchBuyNowOnly` turns on for any non-empty string, even `"false"`.** The server sends `""` unless you ask for Buy Now.
  - Price filters apply to `currentPrice`. `selectedSellerIds` is a comma list (union).
  - **Sort codes** (from the site's own sort dropdown, `column|descending`): `1|0` Ending Soonest, `1|1` Newly Listed (latest end time first), `3|1` Most Bids, `3|0` Least Bids, `4|0` Lowest Price, `4|1` Highest Price, `2|x` Title. Unknown columns fall back to `1`.
- **Excluding categories:** the API has no exclude parameter. Excluding a top-level ID sends every *other* top-level ID. Excluding a lower-level ID keeps the parent in the request and drops matching items afterwards by `catFullName` path or `categoryId`. The response then says so in `notes` and counts the drops in `dropped`. In that case `total` over-counts and a page may hold fewer than `page_size` items. (Asking for a parent's children instead isn't equivalent: items can sit directly on the parent, e.g. Books 15,247 vs 8,280 via its children.)
- **Time zone:** naive timestamps are **Pacific** (`America/Los_Angeles`). Checked three ways: the detail endpoint's `serverTime` matched PST wall time, `remainingTime` matched `endTime` read as PST, and the site's exports are labeled "Ending Date (PT)". The server returns ISO 8601 with the correct PST/PDT offset and recomputes `time_left` itself.
- **Item detail:** `GET /api/ItemDetail/GetItemDetailModelByItemId/{id}` returns 404 for unknown IDs. Images are `imageServer` + `imageUrlString` split on `;`, with backslashes turned into `/`. Bid history (`bidHistory.bidSummary`) is public with masked bidder names.
- **Sellers:** `GET /api/Search/GetActiveLocation` lists about 164 stores as `{sellerId, searchFilterName: "OK, Oklahoma City", searchFilterNameLong: "OK - Oklahoma City - Goodwill Central Oklahoma", pickupCity}`.
- **Closed auctions:** `searchClosedAuctions: "true"` plus `closedAuctionDaysBack` returns ended auctions with `currentPrice` = final price and `remainingTime: "Auction Ended"`. 0-bid (unsold) auctions are included, and history stops at about 90 days (180 and 365 return the same as 90).
- `GET /api/Dashboard/GetCurrentTime` answers GET with 405 (POST only) and isn't used.
- **Search counts can be unstable.** During testing (11 Nov 2026) the site-wide active count dropped from ~762k to ~85k within minutes, and the same query returned different totals on consecutive calls. That's the site's search backend, not this server. If results look thin, retry later.

## Files

```
src/api.ts       HTTP client, request body builder, constants (page size, 10k cap)
src/format.ts    Pacific→ISO time, time left, image URL fix, HTML→text, compact item
src/catalog.ts   24 h category/seller cache, include/exclude planning, keyword blocker
src/tools.ts     Tool logic (pure functions over an injectable transport)
src/index.ts     MCP server: tool registration (all readOnlyHint), stdio entry point
test/unit.test.ts       node:test suite on recorded fixtures + in-memory MCP client
test/live-check.ts      `npm run live`: real stdio round-trip per tool
test/record-fixtures.ts `npm run record`: refresh ../tests/fixtures from the live API
nrun.sh          dev helper: run any command in a node:22 container (for hosts without Node)
```

## Notes

- Errors come back as MCP tool errors with a JSON body `{"error", "hint"}`: bad arguments, 404 items, timeouts (20 s, one retry on network errors, 429 and 5xx), and API shape changes.
- Shipping in search results is often `0`, which means it's calculated at checkout. `get_listing` shows carrier, handling fee and whether shipping is calculated. Exact quotes need a ZIP code, so they aren't fetched.
- Write tools are out of scope. Don't add bidding, buying, login, favorites or watchlist calls.
