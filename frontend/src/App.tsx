import { useEffect, useState } from "react";
import { useDashboard } from "./api";
import type { Link } from "./api";
import { PnlChart } from "./components/PnlChart";
import { ExecutionsTable, OpportunitiesTable, StatusLabel } from "./components/Tables";
import { ago, int, units, usd } from "./format";
import type { Snapshot } from "./types";

const LINK_TEXT: Record<Link, [string, "good" | "warning" | "critical"]> = {
  connecting: ["connecting", "warning"],
  live: ["live", "good"],
  reconnecting: ["reconnecting", "warning"],
  "no-database": ["waiting for engine", "warning"],
};

const CHAIN_NAMES: Record<number, string> = { 31337: "local anvil", 8453: "Base mainnet" };

function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}

function Tile({ label, value, sub, testId }: { label: string; value: string; sub?: string; testId?: string }) {
  return (
    <div className="tile">
      <div className="tile-label">{label}</div>
      <div className="tile-value" data-testid={testId}>
        {value}
      </div>
      {sub && <div className="tile-sub">{sub}</div>}
    </div>
  );
}

function Overview({ data, now }: { data: Snapshot; now: number }) {
  const s = data.status;
  const execs = data.counts.executed ?? 0;
  const reverted = data.counts.reverted ?? 0;
  const rejected = data.counts.rejected ?? 0;
  const would = data.counts.would_execute ?? 0;
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  const topReasons = Object.entries(data.rejections)
    .toSorted((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([r, n]) => `${r} ${int(n)}`)
    .join(" · ");
  return (
    <section className="overview" aria-label="Overview">
      <div className="hero">
        <div className="tile-label">Realised net PnL</div>
        <div className="hero-value" data-testid="pnl-total">
          {usd(data.cumulative_net_usd)}
        </div>
        <div className="tile-sub">
          after gas and flash premium, over {int(execs + reverted)} mined trade{execs + reverted === 1 ? "" : "s"}
          {data.realized.length > 0 &&
            " · " + data.realized.map((r) => `${units(r.realized_profit, r.decimals)} ${r.symbol} gross`).join(" · ")}
        </div>
      </div>
      <div className="tiles">
        <Tile label="Executed" value={int(execs)} sub={`${int(reverted)} reverted (gas only)`} testId="count-executed" />
        <Tile label="Opportunities seen" value={int(total)} sub={would ? `${int(would)} would execute (paper)` : `${int(rejected)} rejected`} />
        <Tile label="Last block" value={int(s.last_block)} sub={`updated ${ago(s.last_update, now)}`} />
        <Tile label="Pools tracked" value={int(s.pools_tracked)} sub={s.flash_premium_bps != null ? `flash premium ${s.flash_premium_bps} bps` : undefined} />
      </div>
      {topReasons && <p className="reasons">Top rejection reasons: {topReasons}</p>}
    </section>
  );
}

function StatusPanel({ data }: { data: Snapshot }) {
  const s = data.status;
  const rows: [string, React.ReactNode][] = [
    ["Mode", <span key="mode" className={`mode mode-${s.mode ?? "unknown"}`}>{s.mode ?? "—"}</span>],
    ["Network", s.network ?? "—"],
    ["Chain id", s.chain_id != null ? `${s.chain_id} (${CHAIN_NAMES[s.chain_id] ?? "unknown"})` : "—"],
    ["RPC", <StatusLabel key="rpc" status={s.rpc_ok === false ? "error" : "ok"} tone={s.rpc_ok === false ? "critical" : "good"} />],
    ["Endpoint", s.rpc ?? "—"],
    ["Executor", s.executor ?? "none (read-only)"],
    ["Signer", s.signer ?? "none (never signs)"],
  ];
  return (
    <dl className="kv">
      {rows.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
      {s.rpc_ok === false && s.last_error && (
        <div>
          <dt>Last error</dt>
          <dd className="sub">{s.last_error}</dd>
        </div>
      )}
    </dl>
  );
}

function ConfigView({ config }: { config: Snapshot["config"] }) {
  const entries = Object.entries(config);
  if (entries.length === 0) return <p className="empty">The engine has not published its settings yet.</p>;
  return (
    <>
      <dl className="kv">
        {entries.map(([k, v]) => (
          <div key={k}>
            <dt>{k}</dt>
            <dd className="mono">
              {k === "live_enabled" ? <StatusLabel status={v ? "LIVE" : "off"} tone={v ? "critical" : "good"} /> : String(v)}
            </dd>
          </div>
        ))}
      </dl>
      <p className="note">
        Read-only. Settings come from the engine&apos;s environment (<code>ARBBOT_*</code>); real-network signing can only be
        enabled there, never from this dashboard.
      </p>
    </>
  );
}

export function App() {
  const { data, link, error } = useDashboard();
  const now = useNow();
  const [linkText, tone] = LINK_TEXT[link];
  return (
    <div className="page">
      <header>
        <h1>arbbot</h1>
        <span className="tagline">cross-DEX flash-loan arbitrage · Base</span>
        <span className="link" data-testid="link">
          <StatusLabel status={linkText} tone={tone} />
        </span>
      </header>
      {error && !data && <p className="banner">Cannot reach the API: {error}. Start it with <code>arbbot api</code>.</p>}
      {data && (
        <main>
          <Overview data={data} now={now} />
          <div className="grid2">
            <section className="card">
              <h2>Cumulative realised PnL (USD)</h2>
              <PnlChart series={data.pnl.series} />
            </section>
            <section className="card">
              <h2>Status</h2>
              <StatusPanel data={data} />
            </section>
          </div>
          <section className="card">
            <h2>Executions</h2>
            <ExecutionsTable rows={data.executions} />
          </section>
          <section className="card">
            <h2>Opportunities</h2>
            <p className="note">Every assessed route, including rejected ones with their machine-readable reason (latest 100).</p>
            <OpportunitiesTable rows={data.opportunities} />
          </section>
          <section className="card">
            <h2>Configuration</h2>
            <ConfigView config={data.config} />
          </section>
        </main>
      )}
    </div>
  );
}
