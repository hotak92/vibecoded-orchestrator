// Count display helpers for the KG collections view and the /codegraph
// page (v0.2.105 lazy-load counts).
//
// A live object count runs only for the acting project's own + shared +
// granted collections (and the explicit "Refresh counts" action); every
// other collection carries a cached number, or none at all. These helpers
// render that third state ("—") and the age of a cached number, in ONE
// place so both views word it identically.

/** "—" when the collection was never counted (or its count was
 *  invalidated), the number otherwise. */
export function formatCount(n: number | null | undefined): string {
  return n === null || n === undefined ? '—' : String(n);
}

/** How long ago `atMs` (epoch ms) was, in words: "just now", "5 min ago",
 *  "3 h ago", "2 d ago". A moment in the future reads as "just now". */
export function ageText(atMs: number, now: number = Date.now()): string {
  const secs = Math.max(0, Math.floor((now - atMs) / 1000));
  if (secs < 60) return 'just now';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins} min ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.floor(hours / 24);
  return `${days} d ago`;
}

/** Human age of a cached count: "" when it has no timestamp. */
export function formatCountAge(
  countedAt: number | null | undefined,
  now: number = Date.now(),
): string {
  if (countedAt === null || countedAt === undefined) return '';
  return `counted ${ageText(countedAt, now)}`;
}

/** Sum of per-class counts for one codegraph card; null when any class
 *  was never counted (a partial sum would read as a real total). */
export function sumCounts(
  parts: Array<number | null | undefined>,
): number | null {
  if (parts.some((p) => p === null || p === undefined)) return null;
  return parts.reduce((acc: number, p) => acc + (p as number), 0);
}
