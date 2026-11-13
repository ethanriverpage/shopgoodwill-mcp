import {
  API_PAGE_SIZE,
  MAX_TOTAL_RECORDS,
  ShopGoodwillApi,
  sleep,
  type RawSearchItem,
  type SearchParams,
} from "./api.js";
import { Catalog, UserError, envBlockedKeywords, keywordBlocker, planCategories, type Seller } from "./catalog.js";
import {
  compactItem,
  fixImageUrl,
  htmlToText,
  itemUrl,
  parsePacific,
  round2,
  timeLeft,
  truncate,
  type CompactItem,
} from "./format.js";

export const MAX_PAGE_SIZE = 100;
export const MAX_API_PAGES_PER_CALL = Math.ceil(MAX_PAGE_SIZE / API_PAGE_SIZE) + 1; // 4
export const PAGE_DELAY_MS = 350;

/** Sort codes taken from the site's own sort dropdown (value "column|descending"). */
export const SORTS = {
  ending_soonest: { col: 1, desc: false },
  newly_listed: { col: 1, desc: true }, // the site's "Newly Listed" = latest end time first
  most_bids: { col: 3, desc: true },
  least_bids: { col: 3, desc: false },
  lowest_price: { col: 4, desc: false },
  highest_price: { col: 4, desc: true },
  title_az: { col: 2, desc: false },
  title_za: { col: 2, desc: true },
} as const;
export type SortKey = keyof typeof SORTS;

export const SOLD_SORTS = {
  recently_ended: { col: 1, desc: true },
  oldest_first: { col: 1, desc: false },
  highest_price: { col: 4, desc: true },
  lowest_price: { col: 4, desc: false },
  most_bids: { col: 3, desc: true },
} as const;
export type SoldSortKey = keyof typeof SOLD_SORTS;

export interface CommonSearchArgs {
  query?: string;
  include_category_ids?: number[];
  exclude_category_ids?: number[];
  seller_ids?: number[];
  min_price?: number;
  max_price?: number;
  search_descriptions?: boolean;
  exclude_keywords?: string[];
  page?: number;
  page_size?: number;
}

export interface SearchListingsArgs extends CommonSearchArgs {
  buy_now_only?: boolean;
  pickup?: "any" | "pickup_only" | "no_pickup";
  sort?: SortKey;
}

export interface SearchSoldArgs extends CommonSearchArgs {
  days_back?: number;
  include_unsold?: boolean;
  sort?: SoldSortKey;
}

export interface ToolDeps {
  api: ShopGoodwillApi;
  catalog: Catalog;
  now?: () => Date;
  pageDelayMs?: number;
}

interface RunResult {
  total: number;
  rawItems: RawSearchItem[];
  apiPagesFetched: number;
  offset: number;
  end: number;
}

function validatePaging(page: number | undefined, pageSize: number | undefined) {
  const p = page ?? 1;
  const s = pageSize ?? 20;
  if (!Number.isInteger(p) || p < 1) throw new UserError("page must be an integer ≥ 1");
  if (!Number.isInteger(s) || s < 1 || s > MAX_PAGE_SIZE) throw new UserError(`page_size must be 1..${MAX_PAGE_SIZE}`);
  const offset = (p - 1) * s;
  if (offset >= MAX_TOTAL_RECORDS) {
    throw new UserError(
      `page ${p} × page_size ${s} starts at result ${offset + 1}, past the API's ${MAX_TOTAL_RECORDS.toLocaleString("en-US")}-result cap.`,
      "Narrow the search (query, categories, price, seller) instead of paging deeper.",
    );
  }
  return { page: p, pageSize: s, offset, end: Math.min(offset + s, MAX_TOTAL_RECORDS) };
}

function validatePrices(min?: number, max?: number) {
  if (min != null && (!Number.isFinite(min) || min < 0)) throw new UserError("min_price must be ≥ 0");
  if (max != null && (!Number.isFinite(max) || max < 0)) throw new UserError("max_price must be ≥ 0");
  if (min != null && max != null && min > max) throw new UserError("min_price is greater than max_price");
}

/** Fetch only the 40-item API pages that cover [offset, end), with a delay between pages. */
async function runPaged(deps: ToolDeps, base: SearchParams, offset: number, end: number): Promise<RunResult> {
  const first = Math.floor(offset / API_PAGE_SIZE) + 1;
  const last = Math.ceil(end / API_PAGE_SIZE);
  if (last - first + 1 > MAX_API_PAGES_PER_CALL) throw new Error("internal: too many API pages for one call");
  const items: RawSearchItem[] = [];
  let total = 0;
  let fetched = 0;
  for (let pg = first; pg <= last; pg++) {
    if (fetched > 0) await sleep(deps.pageDelayMs ?? PAGE_DELAY_MS);
    const r = await deps.api.search({ ...base, page: pg });
    fetched++;
    const got = r.searchResults?.items ?? [];
    if (pg === first) total = r.searchResults?.itemCount ?? 0;
    items.push(...got);
    if (got.length < API_PAGE_SIZE) break; // last page of results
    if (pg * API_PAGE_SIZE >= Math.min(total, MAX_TOTAL_RECORDS)) break;
  }
  const startInFirst = offset - (first - 1) * API_PAGE_SIZE;
  return { total, rawItems: items.slice(startInFirst, startInFirst + (end - offset)), apiPagesFetched: fetched, offset, end };
}

async function prepareCommon(deps: ToolDeps, a: CommonSearchArgs) {
  validatePrices(a.min_price, a.max_price);
  const include = a.include_category_ids ?? [];
  const exclude = a.exclude_category_ids ?? [];
  const cats = include.length || exclude.length ? await deps.catalog.categories() : new Map();
  const plan = planCategories(include, exclude, cats);
  const blockWords = [...envBlockedKeywords(), ...(a.exclude_keywords ?? [])];
  const blocker = keywordBlocker(blockWords);
  const params: SearchParams = {
    searchText: (a.query ?? "").trim(),
    selectedCategoryIds: plan.apiIds,
    selectedSellerIds: a.seller_ids ?? [],
    lowPrice: a.min_price,
    highPrice: a.max_price,
    searchDescriptions: a.search_descriptions,
    now: (deps.now ?? (() => new Date()))(),
  };
  return { plan, blocker, params };
}

function filterItems(
  raw: RawSearchItem[],
  plan: ReturnType<typeof planCategories>,
  blocker: ReturnType<typeof keywordBlocker>,
) {
  let droppedCategory = 0;
  let droppedKeyword = 0;
  const kept: RawSearchItem[] = [];
  for (const it of raw) {
    if (plan.isExcluded(it)) {
      droppedCategory++;
      continue;
    }
    if (blocker && blocker(it.title ?? "")) {
      droppedKeyword++;
      continue;
    }
    kept.push(it);
  }
  return { kept, droppedCategory, droppedKeyword };
}

function withSeller<T extends { seller_id: number }>(x: T, sellers: Map<number, Seller>): T & { seller?: string } {
  const s = sellers.get(x.seller_id);
  return s ? { ...x, seller: s.label } : x;
}

export async function searchListings(deps: ToolDeps, a: SearchListingsArgs) {
  const paging = validatePaging(a.page, a.page_size);
  const sort = SORTS[a.sort ?? "ending_soonest"];
  if (!sort) throw new UserError(`Unknown sort "${a.sort}"`, `Use one of: ${Object.keys(SORTS).join(", ")}`);
  const { plan, blocker, params } = await prepareCommon(deps, a);
  const pickup = a.pickup ?? "any";
  const run = await runPaged(
    deps,
    {
      ...params,
      buyNowOnly: !!a.buy_now_only,
      pickupOnly: pickup === "pickup_only",
      noPickupOnly: pickup === "no_pickup",
      sortColumn: sort.col,
      sortDescending: sort.desc,
    },
    paging.offset,
    paging.end,
  );
  const { kept, droppedCategory, droppedKeyword } = filterItems(run.rawItems, plan, blocker);
  const now = (deps.now ?? (() => new Date()))();
  const sellers = await deps.catalog.sellerMapSafe();
  const reachable = Math.min(run.total, MAX_TOTAL_RECORDS);
  return {
    total: run.total,
    capped_at_10000: run.total > MAX_TOTAL_RECORDS,
    page: paging.page,
    page_size: paging.pageSize,
    has_more: paging.end < reachable,
    returned: kept.length,
    ...(droppedCategory || droppedKeyword
      ? { dropped: { excluded_category: droppedCategory, blocked_keyword: droppedKeyword } }
      : {}),
    ...(plan.notes.length ? { notes: plan.notes } : {}),
    times: "end_time is ISO 8601 with the Pacific offset (the site's own time zone).",
    items: kept.map((it) => withSeller(compactItem(it, now), sellers)),
  };
}

function median(xs: number[]): number | null {
  if (!xs.length) return null;
  const s = [...xs].sort((a, b) => a - b);
  const m = Math.floor(s.length / 2);
  return s.length % 2 ? s[m]! : round2((s[m - 1]! + s[m]!) / 2);
}

export async function searchSold(deps: ToolDeps, a: SearchSoldArgs) {
  const paging = validatePaging(a.page, a.page_size);
  const days = a.days_back ?? 30;
  if (!Number.isInteger(days) || days < 1 || days > 90) {
    throw new UserError("days_back must be 1..90", "The API keeps roughly 90 days of closed auctions; larger values return the same results.");
  }
  const sort = SOLD_SORTS[a.sort ?? "recently_ended"];
  if (!sort) throw new UserError(`Unknown sort "${a.sort}"`, `Use one of: ${Object.keys(SOLD_SORTS).join(", ")}`);
  const { plan, blocker, params } = await prepareCommon(deps, a);
  const run = await runPaged(
    deps,
    { ...params, closedAuctions: true, closedAuctionDaysBack: days, sortColumn: sort.col, sortDescending: sort.desc },
    paging.offset,
    paging.end,
  );
  const f = filterItems(run.rawItems, plan, blocker);
  let unsoldDropped = 0;
  const rows = f.kept.filter((it) => {
    if (a.include_unsold || (it.numBids ?? 0) > 0) return true;
    unsoldDropped++;
    return false;
  });
  const sellers = await deps.catalog.sellerMapSafe();
  const items = rows.map((it) => {
    const end = parsePacific(it.endTime);
    const sold = (it.numBids ?? 0) > 0;
    return withSeller(
      {
        id: it.itemId,
        title: (it.title ?? "").trim(),
        final_price: round2(it.currentPrice),
        bids: it.numBids ?? 0,
        sold,
        ended: end?.iso ?? null,
        category: it.catFullName || it.categoryName || "",
        shipping: round2(it.shippingPrice),
        seller_id: it.sellerId,
        image: fixImageUrl(it.imageURL),
        url: itemUrl(it.itemId),
      },
      sellers,
    );
  });
  const soldPrices = items.filter((x) => x.sold && x.final_price != null).map((x) => x.final_price!);
  const reachable = Math.min(run.total, MAX_TOTAL_RECORDS);
  return {
    total_closed: run.total,
    capped_at_10000: run.total > MAX_TOTAL_RECORDS,
    days_back: days,
    page: paging.page,
    page_size: paging.pageSize,
    has_more: paging.end < reachable,
    returned: items.length,
    dropped: {
      unsold_no_bids: unsoldDropped,
      excluded_category: f.droppedCategory,
      blocked_keyword: f.droppedKeyword,
    },
    price_stats_this_page: soldPrices.length
      ? {
          count: soldPrices.length,
          min: Math.min(...soldPrices),
          median: median(soldPrices),
          mean: round2(soldPrices.reduce((s, x) => s + x, 0) / soldPrices.length),
          max: Math.max(...soldPrices),
        }
      : null,
    notes: [
      "final_price is the closing high bid (shipping not included). total_closed counts unsold auctions too.",
      ...plan.notes,
    ],
    items,
  };
}

export interface GetListingArgs {
  item_id: number;
  description_max_chars?: number;
  include_bid_history?: boolean;
  include_policies?: boolean;
}

export async function getListing(deps: ToolDeps, a: GetListingArgs) {
  if (!Number.isInteger(a.item_id) || a.item_id <= 0) throw new UserError("item_id must be a positive integer", "Use the id from search results or the number in shopgoodwill.com/item/<id>.");
  const maxChars = Math.min(Math.max(a.description_max_chars ?? 3000, 200), 20000);
  const d = await deps.api.itemDetail(a.item_id);
  const now = (deps.now ?? (() => new Date()))();
  const start = parsePacific(d.startTime);
  const end = parsePacific(d.endTime);
  const ended = d.isItemEndTimeExpire === "true" || d.isItemEndTimeExpire === true || (end ? end.date <= now : false) || d.bidHistory?.auctionClosed === true;

  // "195|For The Home|197|Home Decor|201|Lamps/Lighting"
  const catParts = String(d.categoryParentList ?? "").split("|");
  const catPath: { id: number; name: string }[] = [];
  for (let i = 0; i + 1 < catParts.length; i += 2) catPath.push({ id: Number(catParts[i]), name: catParts[i + 1]! });

  const server = typeof d.imageServer === "string" ? d.imageServer : "";
  const images = String(d.imageUrlString ?? "")
    .split(";")
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => fixImageUrl(server ? server.replace(/\/?$/, "/") + s.replace(/^[\\/]+/, "") : s)!);

  const desc = truncate(htmlToText(d.description), maxChars);

  const out: Record<string, unknown> = {
    id: d.itemId,
    title: (d.title ?? "").trim(),
    url: itemUrl(d.itemId),
    status: ended ? "ended" : "active",
    listing_type: d.isAuction ? "auction" : d.buyNowPrice > 0 ? "buy_now" : "other",
    current_price: round2(d.currentPrice),
    starting_price: round2(d.startingPrice),
    next_minimum_bid: ended ? null : round2(d.minimumBid),
    bid_increment: round2(d.bidIncrement),
    bids: d.numberOfBids ?? 0,
    ...(d.buyNowPrice > 0 ? { buy_now_price: round2(d.buyNowPrice) } : {}),
    reserve: d.isItemResearve ? { has_reserve: true, met: !!d.isReserveMet } : { has_reserve: false },
    quantity: d.quantity ?? 1,
    start_time: start?.iso ?? null,
    end_time: end?.iso ?? null,
    time_left: timeLeft(end?.date ?? null, now),
    category: { path: catPath.map((c) => c.name).join(" > "), ids: catPath.map((c) => c.id) },
    seller: {
      id: d.sellerId,
      name: d.sellerCompanyName ?? null,
      location: [d.pickupCity, d.pickupState].filter(Boolean).join(", ") || null,
    },
    shipping: {
      carrier: d.sellerShipperName ?? null,
      price: round2(d.shippingPrice),
      handling: round2(d.handlingPrice),
      calculated_at_checkout: !!d.allowShippingCalculation,
      weight: d.weight ?? null,
      display_weight: d.displayWeight ?? null,
      combined_shipping: d.noCombineShipping === false,
      international: !d.noInternationalShippingMessage,
    },
    pickup: {
      allowed: d.sellerAllowPickup === "true" || d.sellerAllowPickup === true,
      pickup_only: !!(d.pickupOnly || d.storePickupOnly),
      ...(d.pickupHours ? { hours: d.pickupHours } : {}),
    },
    description: desc.text,
    ...(desc.truncated ? { description_truncated: true } : {}),
    images,
  };

  if (a.include_bid_history !== false) {
    const bids = (d.bidHistory?.bidSummary ?? []) as any[];
    out.bid_history = bids.slice(0, 25).map((b) => ({
      bidder: b.bidderName,
      amount: round2(b.amount),
      time: parsePacific(b.time)?.iso ?? b.time,
      ...(b.buyNow ? { buy_now: true } : {}),
    }));
    if (bids.length > 25) out.bid_history_truncated = bids.length;
  }
  if (a.include_policies) {
    out.policies = {
      shipping: truncate(htmlToText(d.shippingPolicy), 1500).text,
      pickup: truncate(htmlToText(d.pickupPolicy), 1500).text,
      seller_notes: truncate(htmlToText(d.sellerItemProfile), 1500).text,
    };
  }
  return out;
}

export interface ListCategoriesArgs {
  name?: string;
  parent_id?: number;
}

export async function listCategories(deps: ToolDeps, a: ListCategoriesArgs) {
  const cats = [...(await deps.catalog.categories()).values()];
  const note =
    "Only two levels are listed. Third-level categories (e.g. 103 Purses) exist; find their IDs via category_id in search results. Any ID works in include/exclude.";
  if (a.parent_id != null) {
    const parent = cats.find((c) => c.id === a.parent_id);
    if (!parent) throw new UserError(`Unknown category ${a.parent_id}`, "Call list_categories with no arguments to see top-level IDs.");
    return {
      parent: { id: parent.id, name: parent.name, path: parent.path.join(" > ") },
      children: cats.filter((c) => c.parentId === parent.id).map((c) => ({ id: c.id, name: c.name })),
      note,
    };
  }
  const q = (a.name ?? "").trim().toLowerCase();
  if (q) {
    const hits = cats.filter((c) => c.name.toLowerCase().includes(q) || c.path.join(" > ").toLowerCase().includes(q));
    return {
      matches: hits.slice(0, 60).map((c) => ({ id: c.id, name: c.name, level: c.level, path: c.path.join(" > ") })),
      ...(hits.length > 60 ? { truncated: hits.length } : {}),
      note,
    };
  }
  const top = cats.filter((c) => c.level === 1);
  return {
    categories: top.map((t) => ({
      id: t.id,
      name: t.name,
      children: cats.filter((c) => c.parentId === t.id).map((c) => `${c.id}:${c.name}`),
    })),
    note,
  };
}

export interface GetSellersArgs {
  query?: string;
  state?: string;
}

export async function getSellers(deps: ToolDeps, a: GetSellersArgs) {
  let list = [...(await deps.catalog.sellerMap()).values()];
  if (a.state) {
    const st = a.state.trim().toUpperCase();
    list = list.filter((s) => s.state.toUpperCase() === st);
  }
  const q = (a.query ?? "").trim().toLowerCase();
  if (q) list = list.filter((s) => `${s.state} ${s.city} ${s.name}`.toLowerCase().includes(q));
  list.sort((x, y) => x.state.localeCompare(y.state) || x.city.localeCompare(y.city));
  return {
    count: list.length,
    sellers: list.map(({ seller_id, state, city, name }) => ({ seller_id, state, city, name })),
    note: "Pass seller_id values as seller_ids to search_listings / search_sold.",
  };
}

export type { CompactItem };
