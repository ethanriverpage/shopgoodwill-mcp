// Re-record test fixtures from the live API: `npm run record`.
// Responses are trimmed (fewer items, no banner/category blobs) to keep the repo small.
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { ShopGoodwillApi, buildSearchBody, fetchTransport } from "../src/api.js";

const dir = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "test", "fixtures");
mkdirSync(dir, { recursive: true });
const t = fetchTransport();
const api = new ShopGoodwillApi(t);
const save = (name: string, v: unknown) => {
  writeFileSync(join(dir, name), JSON.stringify(v, null, 1) + "\n");
  console.log("wrote", name);
};

function trimSearch(r: any, n: number) {
  return {
    ...r,
    categoryListModel: { categoryModel: (r.categoryListModel?.categoryModel ?? []).slice(0, 1) },
    featuredItems: [],
    categories: (r.categories ?? []).slice(0, 2),
    searchResults: { ...r.searchResults, items: (r.searchResults?.items ?? []).slice(0, n) },
  };
}

const search = await t.postJson("/Search/ItemListing", buildSearchBody({ searchText: "lamp" }));
save("search-lamp.json", trimSearch(search, 8));
const firstId = (search as any).searchResults.items[0].itemId;

const closed = await t.postJson("/Search/ItemListing", buildSearchBody({ searchText: "pyrex", closedAuctions: true, closedAuctionDaysBack: 30, sortColumn: 1, sortDescending: true }));
save("closed-pyrex.json", trimSearch(closed, 10));

save("item-detail.json", await t.getJson(`/ItemDetail/GetItemDetailModelByItemId/${firstId}`));
save("categories.json", { data: await api.categories() });
save("locations.json", await api.locations());
