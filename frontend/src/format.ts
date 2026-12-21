const usdFmt = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 });
const intFmt = new Intl.NumberFormat("en-US");

export const usd = (v: number | null | undefined): string => (v == null || Number.isNaN(v) ? "—" : usdFmt.format(v));
export const int = (v: number | null | undefined): string => (v == null ? "—" : intFmt.format(v));

/** Raw integer units (as a decimal string) -> human amount, exact (BigInt), trimmed to `maxFrac` digits. */
export function units(raw: string | null | undefined, decimals: number, maxFrac = 6): string {
  if (raw == null || raw === "") return "—";
  let v = BigInt(raw);
  const neg = v < 0n;
  if (neg) v = -v;
  const base = 10n ** BigInt(decimals);
  const whole = v / base;
  let frac = (v % base).toString().padStart(decimals, "0").slice(0, maxFrac).replace(/0+$/, "");
  if (decimals === 0) frac = "";
  const s = intFmt.format(whole) + (frac ? `.${frac}` : "");
  return (neg ? "-" : "") + s;
}

export const shortHash = (h: string | null | undefined): string => (h ? `${h.slice(0, 10)}…${h.slice(-6)}` : "—");

export function ago(ts: number | null | undefined, now = Date.now() / 1000): string {
  if (!ts) return "—";
  const s = Math.max(0, Math.round(now - ts));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  return `${Math.round(s / 3600)}h ago`;
}

export const time = (ts: number): string => new Date(ts * 1000).toLocaleTimeString("en-GB", { hour12: false });
