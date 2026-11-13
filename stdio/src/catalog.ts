import type { RawCategory, RawLocation, RawSearchItem, ShopGoodwillApi } from "./api.js";

export class UserError extends Error {
  constructor(message: string, public readonly hint?: string) {
    super(message);
    this.name = "UserError";
  }
}

const DAY_MS = 24 * 60 * 60 * 1000;

class TtlCache<T> {
  private value: T | undefined;
  private at = 0;
  private inflight: Promise<T> | undefined;
  constructor(private readonly ttlMs: number, private readonly load: () => Promise<T>) {}
  async get(): Promise<T> {
    if (this.value !== undefined && Date.now() - this.at < this.ttlMs) return this.value;
    if (!this.inflight) {
      this.inflight = this.load()
        .then((v) => {
          this.value = v;
          this.at = Date.now();
          return v;
        })
        .finally(() => {
          this.inflight = undefined;
        });
    }
    return this.inflight;
  }
}

export interface CategoryNode {
  id: number;
  name: string;
  parentId: number | null;
  level: 1 | 2;
  /** Path segments, e.g. ["Clothing", "Women's Clothing"]. */
  path: string[];
}

export interface Seller {
  seller_id: number;
  state: string;
  city: string;
  name: string;
  /** Short label like "OK, Oklahoma City". */
  label: string;
}

export function flattenCategories(tree: RawCategory[]): Map<number, CategoryNode> {
  const out = new Map<number, CategoryNode>();
  for (const top of tree) {
    if (!top?.categoryId) continue;
    const topName = top.categoryName.trim();
    out.set(top.categoryId, { id: top.categoryId, name: topName, parentId: null, level: 1, path: [topName] });
    for (const c of top.childCategories ?? []) {
      if (!c?.categoryId) continue; // level-3 placeholders carry categoryId 0
      const n = c.categoryName.trim();
      out.set(c.categoryId, { id: c.categoryId, name: n, parentId: top.categoryId, level: 2, path: [topName, n] });
    }
  }
  return out;
}

export function parseSeller(l: RawLocation): Seller {
  // searchFilterNameLong: "OK - Oklahoma City - Goodwill Central Oklahoma"
  const parts = (l.searchFilterNameLong ?? "").split(" - ").map((s) => s.trim());
  const state = parts[0] || (l.searchFilterName ?? "").split(",")[0]?.trim() || "";
  const city = parts[1] || l.pickupCity || "";
  const name = parts.slice(2).join(" - ") || l.searchFilterNameLong || "";
  return { seller_id: l.sellerId, state, city, name, label: (l.searchFilterName ?? "").trim() };
}

export class Catalog {
  private cats: TtlCache<Map<number, CategoryNode>>;
  private sellers: TtlCache<Map<number, Seller>>;

  constructor(api: ShopGoodwillApi, ttlMs = DAY_MS) {
    this.cats = new TtlCache(ttlMs, async () => flattenCategories(await api.categories()));
    this.sellers = new TtlCache(ttlMs, async () => {
      const m = new Map<number, Seller>();
      for (const l of await api.locations()) if (l?.sellerId) m.set(l.sellerId, parseSeller(l));
      return m;
    });
  }

  categories(): Promise<Map<number, CategoryNode>> {
    return this.cats.get();
  }

  sellerMap(): Promise<Map<number, Seller>> {
    return this.sellers.get();
  }

  /** Seller map, or an empty map if the endpoint fails (used only to decorate results). */
  async sellerMapSafe(): Promise<Map<number, Seller>> {
    try {
      return await this.sellers.get();
    } catch {
      return new Map();
    }
  }
}

export interface CategoryPlan {
  /** IDs to send in selectedCategoryIds (empty = all categories). */
  apiIds: number[];
  /** Returns true if an item must be dropped client-side. */
  isExcluded: (it: RawSearchItem) => boolean;
  /** True when client-side filtering is active, so the API total over-counts. */
  postFiltered: boolean;
  notes: string[];
}

function pathStartsWith(full: string[], prefix: string[]): boolean {
  if (prefix.length > full.length) return false;
  return prefix.every((seg, i) => seg.toLowerCase() === (full[i] ?? "").toLowerCase());
}

/**
 * Turn include/exclude lists into an API request plus a client-side filter.
 *
 * The API has no exclude parameter, and asking for a parent's children is not the same as
 * asking for the parent (items can sit directly on the parent). So:
 *  - excluded top-level IDs are removed by requesting every *other* top-level category;
 *  - excluded second/third-level IDs are removed client-side by category path / categoryId.
 */
export function planCategories(
  include: number[],
  exclude: number[],
  cats: Map<number, CategoryNode>,
): CategoryPlan {
  const notes: string[] = [];
  const inc = [...new Set(include)];
  const exc = [...new Set(exclude)];
  const excSet = new Set(exc);

  const unknownInc = inc.filter((id) => !cats.has(id));
  if (unknownInc.length) {
    notes.push(
      `Category IDs ${unknownInc.join(", ")} are not in the 2-level category tree; they were sent as-is (third-level IDs such as 103 "Purses" work).`,
    );
  }

  let apiIds: number[];
  if (inc.length) {
    apiIds = inc.filter((id) => !excSet.has(id));
    if (!apiIds.length) throw new UserError("Every included category is also excluded.", "Remove the overlap between include and exclude.");
  } else {
    const topExcluded = exc.filter((id) => cats.get(id)?.level === 1);
    if (topExcluded.length) {
      apiIds = [...cats.values()].filter((c) => c.level === 1 && !excSet.has(c.id)).map((c) => c.id);
      if (!apiIds.length) throw new UserError("All top-level categories are excluded.", "Exclude fewer categories.");
    } else {
      apiIds = [];
    }
  }

  // Everything that is excluded but still reachable through the request gets filtered client-side.
  const excludedPaths = exc.map((id) => cats.get(id)?.path).filter((p): p is string[] => !!p);
  const unknownExc = exc.filter((id) => !cats.has(id));
  if (unknownExc.length) {
    notes.push(`Excluded IDs ${unknownExc.join(", ")} are not in the category tree; items are dropped when their own category ID matches.`);
  }

  const isExcluded = (it: RawSearchItem): boolean => {
    if (!exc.length) return false;
    if (excSet.has(it.categoryId)) return true;
    const full = (it.catFullName ?? "").split(">").map((s) => s.trim()).filter(Boolean);
    return excludedPaths.some((p) => pathStartsWith(full, p));
  };

  // A top-level exclusion is fully handled by the request unless some requested ID might sit
  // underneath it (a known child, or an unknown ID that could be a third-level child).
  const needsPost = exc.some((id) => {
    const c = cats.get(id);
    if (!c || c.level !== 1) return true;
    return apiIds.some((a) => {
      const ac = cats.get(a);
      return !ac || (ac.level === 2 && ac.parentId === id);
    });
  });
  if (needsPost) {
    notes.push("Some exclusions are applied after fetching, so `total` over-counts and a page can hold fewer items than page_size.");
  }

  return { apiIds, isExcluded, postFiltered: needsPost, notes };
}

/** Case-insensitive whole-word matcher for blocked keywords. */
export function keywordBlocker(words: string[]): ((title: string) => string | null) | null {
  const clean = [...new Set(words.map((w) => w.trim()).filter(Boolean))];
  if (!clean.length) return null;
  const res = clean.map((w) => ({
    w,
    re: new RegExp(`(^|[^\\p{L}\\p{N}])${w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}($|[^\\p{L}\\p{N}])`, "iu"),
  }));
  return (title) => res.find((r) => r.re.test(title))?.w ?? null;
}

export function envBlockedKeywords(): string[] {
  return (process.env.SGW_BLOCKED_KEYWORDS ?? "").split(",").map((s) => s.trim()).filter(Boolean);
}
