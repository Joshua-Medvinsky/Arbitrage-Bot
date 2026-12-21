import { useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent } from "react";
import { shortHash, time, usd } from "../format";
import type { PnlPoint } from "../types";

const HEIGHT = 240;
const PAD = { top: 16, right: 84, bottom: 30, left: 64 };

/** Clean ticks that always cover [lo, hi] (the last tick is >= hi, the first <= lo). */
export function niceTicks(lo: number, hi: number, count = 5): number[] {
  if (lo === hi) {
    lo -= 1;
    hi += 1;
  }
  const raw = (hi - lo) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag;
  const first = Math.floor(lo / step);
  const last = Math.ceil(hi / step);
  const out: number[] = [];
  for (let i = first; i <= last; i++) out.push(Number((i * step).toFixed(10)));
  return out;
}

const tickUsd = (v: number, step: number): string =>
  new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: step < 1 ? 2 : 0, minimumFractionDigits: step < 1 ? 2 : 0 }).format(v);

function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [w, setW] = useState(640);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver(([e]) => e && setW(Math.max(320, Math.floor(e.contentRect.width))));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

/** Cumulative realised net PnL in USD, one point per mined trade (reverts count their gas). */
export function PnlChart({ series }: { series: PnlPoint[] }) {
  const [wrapRef, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);

  // point 0 is the start ($0 before the first trade)
  const pts = useMemo(() => [{ k: 0, v: 0, p: null as PnlPoint | null }, ...series.map((p, i) => ({ k: i + 1, v: p.cumulative_usd, p }))], [series]);
  const innerW = width - PAD.left - PAD.right;
  const innerH = HEIGHT - PAD.top - PAD.bottom;
  const ticks = niceTicks(Math.min(0, ...pts.map((d) => d.v)), Math.max(0, ...pts.map((d) => d.v)));
  const yMin = ticks[0] ?? 0;
  const yMax = ticks[ticks.length - 1] ?? 1;
  const tickStep = ticks.length > 1 ? (ticks[1] ?? 1) - (ticks[0] ?? 0) : 1;
  const n = Math.max(1, pts.length - 1);
  const x = (k: number) => PAD.left + (k / n) * innerW;
  const y = (v: number) => PAD.top + (1 - (v - yMin) / (yMax - yMin || 1)) * innerH;

  // step line: the total holds until the next trade lands
  let d = `M${x(0)},${y(0)}`;
  for (let i = 1; i < pts.length; i++) {
    const cur = pts[i];
    const prev = pts[i - 1];
    if (cur && prev) d += ` H${x(cur.k)} V${y(cur.v)}`;
  }
  const last = pts[pts.length - 1] ?? { k: 0, v: 0, p: null };
  const area = `${d} V${y(0)} H${x(0)} Z`;
  const xTicks = n <= 10 ? pts.map((p) => p.k) : niceTicks(0, n, 6).filter((t) => t <= n && Number.isInteger(t));

  const pick = (e: PointerEvent<SVGRectElement>) => {
    const box = e.currentTarget.getBoundingClientRect();
    const k = Math.round(((e.clientX - box.left) / box.width) * n);
    setHover(Math.min(n, Math.max(0, k)));
  };
  const onKey = (e: KeyboardEvent<SVGSVGElement>) => {
    if (e.key === "ArrowRight") setHover((h) => Math.min(n, (h ?? n - 1) + 1));
    else if (e.key === "ArrowLeft") setHover((h) => Math.max(0, (h ?? 1) - 1));
    else if (e.key === "Escape") setHover(null);
  };
  const h = hover == null ? null : pts[hover];

  if (series.length === 0) {
    return <p className="empty">No mined trades yet. The chart starts with the first executed or reverted transaction.</p>;
  }

  return (
    <div className="chart" ref={wrapRef}>
      <svg
        width={width}
        height={HEIGHT}
        role="img"
        aria-label={`Cumulative realised net PnL: ${usd(last.v)} after ${series.length} trades`}
        tabIndex={0}
        onKeyDown={onKey}
        onBlur={() => setHover(null)}
      >
        {ticks.map((t) => (
          <g key={t}>
            <line className={t === 0 ? "axis" : "grid"} x1={PAD.left} x2={PAD.left + innerW} y1={y(t)} y2={y(t)} />
            <text className="tick" x={PAD.left - 8} y={y(t)} textAnchor="end" dominantBaseline="middle">
              {tickUsd(t, tickStep)}
            </text>
          </g>
        ))}
        {xTicks.map((k) => (
          <text key={k} className="tick" x={x(k)} y={HEIGHT - 10} textAnchor="middle">
            {k}
          </text>
        ))}
        <text className="tick" x={PAD.left + innerW} y={HEIGHT - 10} dx={20} textAnchor="start">
          trades
        </text>
        <path className="series-area" d={area} />
        <path className="series-line" d={d} />
        {h && <line className="crosshair" x1={x(h.k)} x2={x(h.k)} y1={PAD.top} y2={PAD.top + innerH} />}
        <circle className="end-dot" cx={x(last.k)} cy={y(last.v)} r={4} />
        <text className="end-label" data-testid="pnl-end-label" x={x(last.k) + 10} y={y(last.v)} dominantBaseline="middle">
          {usd(last.v)}
        </text>
        {h && h.k !== last.k && <circle className="end-dot" cx={x(h.k)} cy={y(h.v)} r={4} />}
        <rect
          className="hit"
          x={PAD.left}
          y={PAD.top}
          width={innerW}
          height={innerH}
          onPointerMove={pick}
          onPointerLeave={() => setHover(null)}
        />
      </svg>
      {h && (
        <div className="tooltip" style={{ left: Math.min(x(h.k) + 12, width - 220), top: PAD.top }} role="status">
          <div className="tt-value">
            <span className="key-line" aria-hidden="true" />
            {usd(h.v)}
          </div>
          {h.p ? (
            <div className="tt-meta">
              after trade {h.k} · {h.p.status} · {h.p.net_usd != null && h.p.net_usd >= 0 ? "+" : ""}
              {usd(h.p.net_usd)}
              <br />
              block {h.p.block ?? "—"} · {time(h.p.ts)} · {shortHash(h.p.tx_hash)}
            </div>
          ) : (
            <div className="tt-meta">start</div>
          )}
        </div>
      )}
      <details className="table-view">
        <summary>Data table</summary>
        <table>
          <thead>
            <tr>
              <th>#</th>
              <th>Time</th>
              <th>Block</th>
              <th>Status</th>
              <th className="num">Trade net</th>
              <th className="num">Cumulative</th>
              <th>Tx</th>
            </tr>
          </thead>
          <tbody>
            {series.map((p, i) => (
              <tr key={p.id}>
                <td>{i + 1}</td>
                <td>{time(p.ts)}</td>
                <td>{p.block ?? "—"}</td>
                <td>{p.status}</td>
                <td className="num">{usd(p.net_usd)}</td>
                <td className="num">{usd(p.cumulative_usd)}</td>
                <td className="mono">{shortHash(p.tx_hash)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </div>
  );
}
