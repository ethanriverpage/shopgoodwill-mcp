#!/usr/bin/env node
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { z } from "zod";
import { ApiError, ShopGoodwillApi, fetchTransport } from "./api.js";
import { Catalog, UserError } from "./catalog.js";
import {
  MAX_PAGE_SIZE,
  SOLD_SORTS,
  SORTS,
  getListing,
  getSellers,
  listCategories,
  searchListings,
  searchSold,
  type ToolDeps,
} from "./tools.js";

const RO = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: true } as const;

const INSTRUCTIONS = `Read-only access to ShopGoodwill.com (Goodwill's online auction site): search live listings, view one listing, browse categories and sellers, and look up closed auctions for price research.
No account actions exist: this server cannot bid, buy, log in or change anything.
Times are Pacific (the site's zone) and returned as ISO 8601 with offset. Each query reaches at most 10,000 results; narrow the search rather than paging deep.`;

export function buildServer(deps: ToolDeps): McpServer {
  const server = new McpServer({ name: "shopgoodwill", version: "0.1.0" }, { instructions: INSTRUCTIONS });

  const ok = (data: unknown) => ({ content: [{ type: "text" as const, text: JSON.stringify(data) }] });
  const fail = (e: unknown) => {
    let body: { error: string; hint?: string };
    if (e instanceof UserError || e instanceof ApiError) body = { error: e.message, ...(e.hint ? { hint: e.hint } : {}) };
    else body = { error: `Unexpected error: ${(e as Error)?.message ?? String(e)}` };
    return { isError: true, content: [{ type: "text" as const, text: JSON.stringify(body) }] };
  };
  const wrap =
    <A,>(fn: (a: A) => Promise<unknown>) =>
    async (a: A) => {
      try {
        return ok(await fn(a));
      } catch (e) {
        return fail(e);
      }
    };

  const ids = z.array(z.number().int().positive()).max(60);
  const common = {
    query: z.string().max(200).optional().describe("Keywords matched against titles (and descriptions if search_descriptions)."),
    include_category_ids: ids.optional().describe("Only these categories (any level; union). IDs from list_categories or category_id in results."),
    exclude_category_ids: ids
      .optional()
      .describe("Drop these categories. Top-level ones are excluded by the API request; lower levels are filtered after fetching, so totals then over-count."),
    seller_ids: ids.optional().describe("Only these sellers (Goodwill stores). IDs from get_sellers."),
    min_price: z.number().min(0).optional().describe("Minimum current price in USD."),
    max_price: z.number().min(0).optional().describe("Maximum current price in USD."),
    search_descriptions: z.boolean().optional().describe("Also match the query against item descriptions (more, looser results)."),
    exclude_keywords: z
      .array(z.string().min(1).max(60))
      .max(30)
      .optional()
      .describe("Drop items whose title contains any of these words (case-insensitive, whole word). Adds to SGW_BLOCKED_KEYWORDS."),
    page: z.number().int().min(1).optional().describe("1-based page (default 1). page × page_size can't exceed 10,000."),
    page_size: z.number().int().min(1).max(MAX_PAGE_SIZE).optional().describe(`Items per page, 1-${MAX_PAGE_SIZE} (default 20).`),
  };

  server.registerTool(
    "search_listings",
    {
      title: "Search ShopGoodwill listings",
      description:
        "Search active ShopGoodwill auctions and Buy Now items. Returns total count, whether the 10,000-result cap applies, has_more, and compact items: id, title, price, bids, buy_now_price, end_time (ISO, Pacific offset), time_left, category path, shipping (often 0 = calculated at checkout), seller, image, url. Use get_listing for full details.",
      inputSchema: {
        ...common,
        buy_now_only: z.boolean().optional().describe("Only items with a Buy Now price."),
        pickup: z.enum(["any", "pickup_only", "no_pickup"]).optional().describe("Local pickup filter (default any)."),
        sort: z.enum(Object.keys(SORTS) as [keyof typeof SORTS, ...(keyof typeof SORTS)[]]).optional().describe("Default ending_soonest. newly_listed = latest end time first (what the site calls Newly Listed)."),
      },
      annotations: { ...RO, title: "Search ShopGoodwill listings" },
    },
    wrap((a) => searchListings(deps, a)),
  );

  server.registerTool(
    "get_listing",
    {
      title: "Get one ShopGoodwill listing",
      description:
        "Full details for one item: prices, next minimum bid, reserve, times, category, seller and pickup location, shipping info, plain-text description, all image URLs and public bid history (bidder names are masked by the site). Works for ended items too.",
      inputSchema: {
        item_id: z.number().int().positive().describe("Item ID (from search results, or the number in shopgoodwill.com/item/<id>)."),
        description_max_chars: z.number().int().min(200).max(20000).optional().describe("Truncate description (default 3000)."),
        include_bid_history: z.boolean().optional().describe("Default true (up to 25 bids, newest first)."),
        include_policies: z.boolean().optional().describe("Include seller shipping/pickup policy text (default false)."),
      },
      annotations: { ...RO, title: "Get one ShopGoodwill listing" },
    },
    wrap((a) => getListing(deps, a)),
  );

  server.registerTool(
    "list_categories",
    {
      title: "List ShopGoodwill categories",
      description:
        "Category IDs for filtering. No arguments: the 29 top-level categories with their children as 'id:name'. name: substring search across names/paths. parent_id: children of one category. Cached for 24 h.",
      inputSchema: {
        name: z.string().max(80).optional().describe("Case-insensitive substring, e.g. 'camera'."),
        parent_id: z.number().int().positive().optional().describe("List the children of this category."),
      },
      annotations: { ...RO, title: "List ShopGoodwill categories" },
    },
    wrap((a) => listCategories(deps, a)),
  );

  server.registerTool(
    "search_sold",
    {
      title: "Search closed ShopGoodwill auctions",
      description:
        "Closed auctions from the last 1-90 days with final prices, for valuing items. By default only items that received bids (sold) are returned; price_stats_this_page gives count/min/median/mean/max of those. Same filters as search_listings.",
      inputSchema: {
        ...common,
        days_back: z.number().int().min(1).max(90).optional().describe("How many days back (default 30, max ~90 kept by the site)."),
        include_unsold: z.boolean().optional().describe("Also return auctions that ended with no bids (default false)."),
        sort: z.enum(Object.keys(SOLD_SORTS) as [keyof typeof SOLD_SORTS, ...(keyof typeof SOLD_SORTS)[]]).optional().describe("Default recently_ended."),
      },
      annotations: { ...RO, title: "Search closed ShopGoodwill auctions" },
    },
    wrap((a) => searchSold(deps, a)),
  );

  server.registerTool(
    "get_sellers",
    {
      title: "List ShopGoodwill sellers",
      description: "Goodwill stores selling on ShopGoodwill: seller_id, state, city, organization name. Filter by state code or a text query. Cached for 24 h.",
      inputSchema: {
        query: z.string().max(80).optional().describe("Substring of state/city/name, e.g. 'Portland' or 'Orange County'."),
        state: z.string().length(2).optional().describe("Two-letter state code, e.g. 'CA'."),
      },
      annotations: { ...RO, title: "List ShopGoodwill sellers" },
    },
    wrap((a) => getSellers(deps, a)),
  );

  return server;
}

export function defaultDeps(): ToolDeps {
  const api = new ShopGoodwillApi(fetchTransport());
  return { api, catalog: new Catalog(api) };
}

async function main() {
  const server = buildServer(defaultDeps());
  await server.connect(new StdioServerTransport());
  console.error("shopgoodwill-mcp running on stdio (read-only)");
}

function isMain(): boolean {
  try {
    return !!process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}
if (isMain()) {
  main().catch((e) => {
    console.error(e);
    process.exit(1);
  });
}
