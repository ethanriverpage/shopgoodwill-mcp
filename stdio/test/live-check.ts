// Manual live check: `npm run live`. Spawns the built server over stdio and calls every tool once
// against the real API. Prints a short summary per tool; exits non-zero on any failure.
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const entry = join(dirname(fileURLToPath(import.meta.url)), "..", "src", "index.js");
const client = new Client({ name: "live-check", version: "0" });
await client.connect(new StdioClientTransport({ command: process.execPath, args: [entry], stderr: "inherit" }));

let failed = 0;
async function call(name: string, args: Record<string, unknown>, summarize: (r: any) => unknown, expectError = false) {
  const t0 = Date.now();
  const res: any = await client.callTool({ name, arguments: args });
  const text: string = res.content?.[0]?.text ?? "";
  const ms = Date.now() - t0;
  if (res.isError || expectError) {
    const good = !!res.isError === expectError;
    if (!good) failed++;
    console.log(`${good ? "ok  " : "FAIL"} ${name} ${expectError ? "(expected error) " : ""}${JSON.stringify(args)} (${ms} ms): ${text.slice(0, 300)}`);
    return null;
  }
  const r = JSON.parse(text);
  console.log(`ok   ${name} ${JSON.stringify(args)} (${ms} ms, ${text.length} chars)\n     ${JSON.stringify(summarize(r))}`);
  return r;
}

const { tools } = await client.listTools();
console.log("tools:", tools.map((t) => t.name).join(", "));

const s = await call("search_listings", { query: "pyrex", page_size: 5, exclude_category_ids: [99] }, (r) => ({
  total: r.total, capped: r.capped_at_10000, has_more: r.has_more, first: r.items[0],
}));
await call("search_listings", { include_category_ids: [10], exclude_category_ids: [27], page: 2, page_size: 50, sort: "most_bids" }, (r) => ({
  total: r.total, returned: r.returned, dropped: r.dropped,
  womens_left: r.items.filter((x: any) => x.category.startsWith("Clothing > Women's Clothing")).length,
  bids_sorted_desc: r.items.every((x: any, i: number, a: any[]) => i === 0 || a[i - 1].bids >= x.bids),
}));
await call("search_listings", { page: 250, page_size: 40 }, (r) => ({ total: r.total, capped: r.capped_at_10000, returned: r.returned, has_more: r.has_more }));
await call("search_listings", { page: 251, page_size: 40 }, () => null, true);
const id = s?.items?.[0]?.id;
if (id) {
  await call("get_listing", { item_id: id }, (r) => ({
    id: r.id, status: r.status, price: r.current_price, end: r.end_time, left: r.time_left, seller: r.seller,
    images: r.images.length, bids: r.bid_history?.length, desc: r.description.slice(0, 120),
  }));
}
await call("get_listing", { item_id: 1 }, () => null, true);
await call("list_categories", { name: "camera" }, (r) => r.matches);
await call("search_sold", { query: "pyrex cinderella", days_back: 30, page_size: 20 }, (r) => ({
  total_closed: r.total_closed, returned: r.returned, dropped: r.dropped, stats: r.price_stats_this_page, first: r.items[0],
}));
await call("get_sellers", { state: "OR" }, (r) => r);

await client.close();
console.log(failed ? `\n${failed} unexpected result(s)` : "\nall live checks passed");
process.exit(failed ? 1 : 0);
