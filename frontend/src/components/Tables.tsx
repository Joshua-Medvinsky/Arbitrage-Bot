import { useState } from "react";
import { shortHash, time, units, usd } from "../format";
import type { Execution, Opportunity } from "../types";

type Tone = "good" | "warning" | "serious" | "critical" | "neutral";

const TONE: Record<string, Tone> = {
  success: "good",
  executed: "good",
  would_execute: "good",
  pending: "warning",
  rejected: "neutral",
  reverted: "critical",
  dropped: "serious",
};
/** "A->B on X | B->A on Y" -> one line per leg, with arrows that cannot break across lines. */
export function Route({ route }: { route: string | null }) {
  if (!route) return <>—</>;
  return (
    <>
      {route.split(" | ").map((leg, i) => (
        <div key={i} className="leg">
          {leg.replaceAll("->", "\u00a0→\u00a0")}
        </div>
      ))}
    </>
  );
}

const ICON: Record<Tone, string> = { good: "✓", warning: "◷", serious: "!", critical: "✕", neutral: "–" };

/** Status = icon + label; the icon carries the status color, the label stays in text ink. */
export function StatusLabel({ status, tone }: { status: string; tone?: Tone }) {
  const t = tone ?? TONE[status] ?? "neutral";
  return (
    <span className={`status status-${t}`}>
      <span className="status-icon" aria-hidden="true">
        {ICON[t]}
      </span>
      {status.replace("_", " ")}
    </span>
  );
}

export function ExecutionsTable({ rows }: { rows: Execution[] }) {
  if (rows.length === 0) return <p className="empty">No transactions sent yet.</p>;
  return (
    <div className="scroll">
      <table data-testid="executions">
        <thead>
          <tr>
            <th>Time</th>
            <th>Status</th>
            <th>Route</th>
            <th className="num">Borrowed</th>
            <th className="num">Predicted</th>
            <th className="num">Realised</th>
            <th className="num">Gas</th>
            <th className="num">Net (USD)</th>
            <th>Tx</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((e) => (
            <tr key={e.id} data-testid={`execution-${e.tx_hash}`}>
              <td>{time(e.ts)}</td>
              <td>
                <StatusLabel status={e.status} />
                {e.error && <div className="sub">{e.error}</div>}
              </td>
              <td className="route">
                <Route route={e.route} />
              </td>
              <td className="num">
                {units(e.amount, e.borrow_decimals)} {e.borrow_symbol}
              </td>
              <td className="num">{units(e.predicted_profit, e.borrow_decimals)}</td>
              <td className="num" data-testid="realized">
                {units(e.realized_profit, e.borrow_decimals)}
              </td>
              <td className="num">
                {e.gas_used != null ? e.gas_used.toLocaleString("en-US") : "—"}
                {e.gas_cost_token && <div className="sub">{units(e.gas_cost_token, e.borrow_decimals)} {e.borrow_symbol}</div>}
              </td>
              <td className="num strong">{usd(e.realized_net_usd)}</td>
              <td className="mono" title={e.tx_hash}>
                {shortHash(e.tx_hash)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const FILTERS = ["all", "executed", "would_execute", "reverted", "rejected"] as const;

export function OpportunitiesTable({ rows }: { rows: Opportunity[] }) {
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("all");
  const shown = filter === "all" ? rows : rows.filter((o) => o.status === filter);
  return (
    <>
      <div className="filters" role="group" aria-label="Filter opportunities by status">
        {FILTERS.map((f) => (
          <button key={f} type="button" className={f === filter ? "chip on" : "chip"} aria-pressed={f === filter} onClick={() => setFilter(f)}>
            {f.replace("_", " ")}
          </button>
        ))}
      </div>
      {shown.length === 0 ? (
        <p className="empty">Nothing recorded{filter === "all" ? " yet" : ` with status “${filter.replace("_", " ")}”`}.</p>
      ) : (
        <div className="scroll">
          <table data-testid="opportunities">
            <thead>
              <tr>
                <th>Block</th>
                <th>Outcome</th>
                <th>Route</th>
                <th className="num">Edge</th>
                <th className="num">Size</th>
                <th className="num">Gross</th>
                <th className="num">Net (USD)</th>
                <th>Why</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((o) => (
                <tr key={o.id}>
                  <td>{o.block}</td>
                  <td>
                    <StatusLabel status={o.status} />
                    {o.reason && <div className="sub mono">{o.reason}</div>}
                  </td>
                  <td className="route">
                    <Route route={o.route} />
                  </td>
                  <td className="num">{o.edge_bps == null ? "—" : `${o.edge_bps.toFixed(1)} bps`}</td>
                  <td className="num">{o.amount ? `${units(o.amount, o.borrow_decimals)} ${o.borrow_symbol}` : "—"}</td>
                  <td className="num">{units(o.gross_profit, o.borrow_decimals)}</td>
                  <td className="num">{usd(o.predicted_net_usd)}</td>
                  <td className="detail">{o.detail ?? (o.tx_hash ? shortHash(o.tx_hash) : "")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
