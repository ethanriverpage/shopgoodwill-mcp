// Thin, read-only client for the ShopGoodwill buyer API.
// Only GET endpoints and the POST search endpoint (which is a query, not a mutation) are used.
// No auth, no cookies, no personal data in headers.

export const API_BASE = "https://buyerapi.shopgoodwill.com/api";
export const SITE_BASE = "https://shopgoodwill.com";
export const IMAGE_BASE = "https://shopgoodwillimages.azureedge.net/production/";

/** The API always returns 40 items per page and ignores `pageSize`. */
export const API_PAGE_SIZE = 40;
/** The API stops returning meaningful results past this many records per query. */
export const MAX_TOTAL_RECORDS = 10_000;
export const MAX_API_PAGE = MAX_TOTAL_RECORDS / API_PAGE_SIZE; // 250

const USER_AGENT = "shopgoodwill-mcp/0.1 (read-only search client)";

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status?: number,
    public readonly hint?: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** Raw item as returned by Search/ItemListing (only the fields we use). */
export interface RawSearchItem {
  itemId: number;
  categoryId: number;
  categoryName: string;
  title: string;
  currentPrice: number;
  numBids: number;
  minimumBid: number;
  startTime: string;
  endTime: string;
  buyNowPrice: number;
  imageURL: string;
  shippingPrice: number;
  remainingTime: string;
  startingPrice: number;
  sellerId: number;
  catFullName: string;
  catLevelNum: number;
  listingType: number;
  itemQuantity?: number;
  discountedBuyNowPrice?: number;
}

export interface RawSearchResponse {
  searchResults?: { items?: RawSearchItem[] | null; itemCount?: number } | null;
  maxTotalRecords?: number;
  [k: string]: unknown;
}

export interface RawCategory {
  categoryId: number;
  categoryName: string;
  parentCatId: number | null;
  shortName?: string;
  childCategories?: RawCategory[] | null;
}

export interface RawLocation {
  sellerId: number;
  searchFilterName: string;
  searchFilterNameLong: string;
  pickupCity: string;
}

export type RawItemDetail = Record<string, any>;

/** Options that map 1:1 onto the ItemListing body. */
export interface SearchParams {
  searchText?: string;
  selectedCategoryIds?: number[];
  selectedSellerIds?: number[];
  lowPrice?: number;
  highPrice?: number;
  buyNowOnly?: boolean;
  pickupOnly?: boolean;
  noPickupOnly?: boolean;
  searchDescriptions?: boolean;
  closedAuctions?: boolean;
  closedAuctionDaysBack?: number;
  sortColumn?: number;
  sortDescending?: boolean;
  page?: number;
  /** Used to fill closedAuctionEndingDate (MM/DD/YYYY, Pacific). Defaults to now. */
  now?: Date;
}

function pacificDateMDY(d: Date): string {
  const p = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Los_Angeles",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(d);
  const g = (t: string) => p.find((x) => x.type === t)!.value;
  return `${g("month")}/${g("day")}/${g("year")}`;
}

/**
 * Build the exact body shape the website sends. Most values are strings.
 * Quirks found against the live API:
 *  - `searchBuyNowOnly` turns ON for any non-empty string (even "false"), so send "" unless wanted.
 *  - `categoryId` on its own does not filter; `selectedCategoryIds` (comma list) does, for any level.
 *  - `pageSize` is ignored; the API always returns 40.
 */
export function buildSearchBody(p: SearchParams): Record<string, unknown> {
  const page = p.page ?? 1;
  if (!Number.isInteger(page) || page < 1 || page > MAX_API_PAGE) {
    throw new ApiError(`page ${page} is outside 1..${MAX_API_PAGE}`, undefined, "The API caps every query at 10,000 results.");
  }
  return {
    isSize: false,
    isWeddingCatagory: "false",
    isMultipleCategoryIds: false,
    isFromHeaderMenuTab: false,
    layout: "grid",
    isFromHomePage: false,
    searchText: p.searchText ?? "",
    selectedGroup: "",
    selectedCategoryIds: (p.selectedCategoryIds ?? []).join(","),
    selectedSellerIds: (p.selectedSellerIds ?? []).join(","),
    lowPrice: String(p.lowPrice ?? 0),
    highPrice: String(p.highPrice ?? 999999),
    searchBuyNowOnly: p.buyNowOnly ? "true" : "",
    searchPickupOnly: String(!!p.pickupOnly),
    searchNoPickupOnly: String(!!p.noPickupOnly),
    searchOneCentShippingOnly: "false",
    searchDescriptions: String(!!p.searchDescriptions),
    searchClosedAuctions: String(!!p.closedAuctions),
    closedAuctionEndingDate: pacificDateMDY(p.now ?? new Date()),
    closedAuctionDaysBack: String(p.closedAuctionDaysBack ?? 7),
    searchCanadaShipping: "false",
    searchInternationalShippingOnly: "false",
    sortColumn: String(p.sortColumn ?? 1),
    page: String(page),
    pageSize: String(API_PAGE_SIZE),
    sortDescending: String(!!p.sortDescending),
    savedSearchId: 0,
    useBuyerPrefs: "true",
    searchUSOnlyShipping: "false",
    categoryLevelNo: "1",
    partNumber: "",
    catIds: "",
    categoryLevel: 1,
    categoryId: 0,
  };
}

/** Minimal transport interface so tests can inject recorded responses. */
export interface Transport {
  getJson(path: string): Promise<unknown>;
  postJson(path: string, body: unknown): Promise<unknown>;
}

export interface FetchTransportOptions {
  timeoutMs?: number;
  retries?: number;
  fetchImpl?: typeof fetch;
}

export function fetchTransport(opts: FetchTransportOptions = {}): Transport {
  const timeoutMs = opts.timeoutMs ?? 20_000;
  const retries = opts.retries ?? 1;
  const f = opts.fetchImpl ?? fetch;

  async function call(method: "GET" | "POST", path: string, body?: unknown): Promise<unknown> {
    const url = API_BASE + path;
    let lastErr: unknown;
    for (let attempt = 0; attempt <= retries; attempt++) {
      if (attempt > 0) {
        console.error(`shopgoodwill-mcp: retrying ${method} ${path.split("?")[0]} after: ${(lastErr as Error)?.message}`);
        await sleep(800 * attempt);
      }
      let res: Response;
      try {
        res = await f(url, {
          method,
          headers: {
            Accept: "application/json, text/plain, */*",
            "User-Agent": USER_AGENT,
            ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
          },
          body: body !== undefined ? JSON.stringify(body) : undefined,
          signal: AbortSignal.timeout(timeoutMs),
        });
      } catch (e: any) {
        lastErr = new ApiError(
          e?.name === "TimeoutError" ? `ShopGoodwill API timed out after ${timeoutMs} ms` : `Network error: ${e?.message ?? e}`,
          undefined,
          "Check internet access; the site may be down or slow. Try again shortly.",
        );
        continue;
      }
      if (res.status === 404) {
        throw new ApiError("Not found (HTTP 404)", 404);
      }
      if (res.status === 429 || res.status >= 500) {
        lastErr = new ApiError(`ShopGoodwill API returned HTTP ${res.status}`, res.status, "Temporary server problem or rate limit; try again in a minute.");
        continue;
      }
      if (!res.ok) {
        throw new ApiError(`ShopGoodwill API returned HTTP ${res.status}`, res.status, "The request was rejected; the API may have changed.");
      }
      const text = await res.text();
      if (!text) throw new ApiError("ShopGoodwill API returned an empty body", res.status);
      try {
        return JSON.parse(text);
      } catch {
        throw new ApiError("ShopGoodwill API returned non-JSON", res.status, "The API may be down for maintenance or may have changed.");
      }
    }
    throw lastErr;
  }

  return {
    getJson: (path) => call("GET", path),
    postJson: (path, body) => call("POST", path, body),
  };
}

export function sleep(ms: number): Promise<void> {
  return new Promise((r) => setTimeout(r, ms));
}

export class ShopGoodwillApi {
  constructor(private readonly t: Transport) {}

  async search(p: SearchParams): Promise<RawSearchResponse> {
    const r = (await this.t.postJson("/Search/ItemListing", buildSearchBody(p))) as RawSearchResponse;
    if (!r || typeof r !== "object" || !("searchResults" in r)) {
      throw new ApiError("Unexpected search response shape (no searchResults)", undefined, "The API may have changed.");
    }
    return r;
  }

  async itemDetail(itemId: number): Promise<RawItemDetail> {
    try {
      const r = (await this.t.getJson(`/ItemDetail/GetItemDetailModelByItemId/${itemId}`)) as RawItemDetail;
      if (!r || typeof r !== "object" || r.itemId == null) {
        throw new ApiError(`No listing data for item ${itemId}`, undefined, "Check the item ID.");
      }
      return r;
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        throw new ApiError(`Item ${itemId} not found`, 404, "The ID may be wrong, or the listing was removed. IDs come from search_listings / search_sold.");
      }
      throw e;
    }
  }

  async categories(): Promise<RawCategory[]> {
    const r = (await this.t.getJson("/Category/GetAllCategoriesByPageType?PageType=0")) as { data?: RawCategory[] };
    if (!r || !Array.isArray(r.data)) throw new ApiError("Unexpected category response shape", undefined, "The API may have changed.");
    return r.data;
  }

  async locations(): Promise<RawLocation[]> {
    const r = (await this.t.getJson("/Search/GetActiveLocation")) as RawLocation[];
    if (!Array.isArray(r)) throw new ApiError("Unexpected seller list response shape", undefined, "The API may have changed.");
    return r;
  }
}
