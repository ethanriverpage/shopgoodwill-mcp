import { IMAGE_BASE, SITE_BASE, type RawSearchItem } from "./api.js";

const TZ = "America/Los_Angeles";

/** Offset in minutes of America/Los_Angeles at the given instant (e.g. -480 for PST). */
function pacificOffsetMinutes(instant: Date): number {
  const s = new Intl.DateTimeFormat("en-US", { timeZone: TZ, timeZoneName: "longOffset" })
    .formatToParts(instant)
    .find((p) => p.type === "timeZoneName")!.value; // "GMT-08:00"
  const m = /GMT([+-])(\d{2}):(\d{2})/.exec(s);
  if (!m) return 0;
  const v = Number(m[2]) * 60 + Number(m[3]);
  return m[1] === "-" ? -v : v;
}

function fmtOffset(min: number): string {
  const sign = min < 0 ? "-" : "+";
  const a = Math.abs(min);
  return `${sign}${String(Math.floor(a / 60)).padStart(2, "0")}:${String(a % 60).padStart(2, "0")}`;
}

/**
 * The API returns naive timestamps in Pacific time (verified: the item page's serverTime and
 * remainingTime line up with America/Los_Angeles, and the site labels exports "Ending Date (PT)").
 * Returns { iso: "2026-11-11T13:31:53-08:00", date } or null when unparseable.
 */
export function parsePacific(naive: string | null | undefined): { iso: string; date: Date } | null {
  if (!naive) return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})/.exec(naive);
  if (!m) return null;
  const [, y, mo, d, h, mi, s] = m.map(Number) as unknown as number[];
  const asUtc = Date.UTC(y!, mo! - 1, d!, h!, mi!, s!);
  // Two passes handle DST transitions.
  let off = pacificOffsetMinutes(new Date(asUtc));
  off = pacificOffsetMinutes(new Date(asUtc - off * 60_000));
  const date = new Date(asUtc - off * 60_000);
  return { iso: `${naive.slice(0, 19)}${fmtOffset(off)}`, date };
}

/** "2d 3h", "4h 12m", "7m 36s", or "ended". */
export function timeLeft(end: Date | null, now: Date): string | null {
  if (!end) return null;
  let s = Math.floor((end.getTime() - now.getTime()) / 1000);
  if (s <= 0) return "ended";
  const d = Math.floor(s / 86400);
  s -= d * 86400;
  const h = Math.floor(s / 3600);
  s -= h * 3600;
  const m = Math.floor(s / 60);
  s -= m * 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m ${s}s`;
}

export function fixImageUrl(u: string | null | undefined): string | null {
  if (!u) return null;
  const fixed = u.replace(/\\/g, "/");
  if (/^https?:\/\//i.test(fixed)) return fixed;
  return IMAGE_BASE + fixed.replace(/^\/+/, "");
}

export function itemUrl(itemId: number): string {
  return `${SITE_BASE}/item/${itemId}`;
}

export function round2(n: unknown): number | null {
  if (typeof n !== "number" || !Number.isFinite(n)) return null;
  return Math.round(n * 100) / 100;
}

export interface CompactItem {
  id: number;
  title: string;
  price: number | null;
  bids: number;
  buy_now_price?: number;
  end_time: string | null;
  time_left: string | null;
  category: string;
  category_id: number;
  shipping: number | null;
  seller_id: number;
  image: string | null;
  url: string;
}

export function compactItem(it: RawSearchItem, now: Date): CompactItem {
  const end = parsePacific(it.endTime);
  const out: CompactItem = {
    id: it.itemId,
    title: (it.title ?? "").trim(),
    price: round2(it.currentPrice),
    bids: it.numBids ?? 0,
    end_time: end?.iso ?? null,
    time_left: timeLeft(end?.date ?? null, now),
    category: it.catFullName || it.categoryName || "",
    category_id: it.categoryId,
    shipping: round2(it.shippingPrice),
    seller_id: it.sellerId,
    image: fixImageUrl(it.imageURL),
    url: itemUrl(it.itemId),
  };
  if (it.buyNowPrice && it.buyNowPrice > 0) out.buy_now_price = round2(it.buyNowPrice)!;
  return out;
}

const ENTITIES: Record<string, string> = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", "#39": "'", rsquo: "’", lsquo: "‘",
  rdquo: "”", ldquo: "“", ndash: "–", mdash: "—", hellip: "…", deg: "°", frac12: "½", times: "×",
};

/** Very small HTML → plain text converter, good enough for listing descriptions. */
export function htmlToText(html: string | null | undefined): string {
  if (!html) return "";
  let s = html
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, "")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<li[^>]*>/gi, "\n• ")
    .replace(/<\/(p|div|h[1-6]|tr|ul|ol|table)>/gi, "\n")
    .replace(/<[^>]+>/g, "");
  s = s.replace(/&(#\d+|#x[0-9a-f]+|[a-z0-9]+);/gi, (m, e: string) => {
    if (e[0] === "#") {
      const code = e[1]?.toLowerCase() === "x" ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
      return Number.isFinite(code) ? String.fromCodePoint(code) : m;
    }
    return ENTITIES[e.toLowerCase()] ?? m;
  });
  return s
    .replace(/[ \t ]+/g, " ")
    .replace(/ *\n */g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

export function truncate(s: string, max: number): { text: string; truncated: boolean } {
  if (s.length <= max) return { text: s, truncated: false };
  return { text: s.slice(0, max).trimEnd() + "…", truncated: true };
}
