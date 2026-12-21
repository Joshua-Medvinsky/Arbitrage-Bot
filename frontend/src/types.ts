// Shapes returned by bot/arbbot/api.py. Token amounts are raw integer units as strings.

export type Mode = "scenario" | "fork" | "paper" | "live";

export interface EngineStatus {
  mode?: Mode;
  network?: string;
  chain_id?: number;
  rpc?: string;
  rpc_ok?: boolean;
  last_error?: string;
  last_block?: number;
  last_update?: number;
  blocks_processed?: number;
  pools_tracked?: number;
  pools_ignored?: number;
  flash_premium_bps?: number;
  executor?: string | null;
  signer?: string | null;
  started_at?: number;
}

export interface RealizedToken {
  token: string;
  symbol: string;
  decimals: number;
  success: number;
  reverted: number;
  realized_profit: string;
  net_usd: number;
}

export interface Opportunity {
  id: number;
  ts: number;
  block: number;
  pair: string;
  route: string;
  borrow_symbol: string;
  borrow_decimals: number;
  edge_bps: number | null;
  amount: string | null;
  gross_profit: string | null;
  gas_cost_token: string | null;
  predicted_net: string | null;
  predicted_net_usd: number | null;
  min_profit: string | null;
  simulated_profit: string | null;
  status: "executed" | "rejected" | "reverted" | "pending" | "would_execute";
  reason: string | null;
  detail: string | null;
  tx_hash: string | null;
}

export interface Execution {
  id: number;
  opportunity_id: number;
  ts: number;
  tx_hash: string;
  block: number | null;
  status: "pending" | "success" | "reverted" | "dropped";
  route: string | null;
  borrow_symbol: string;
  borrow_decimals: number;
  amount: string;
  predicted_profit: string;
  realized_profit: string | null;
  gas_used: number | null;
  gas_cost_token: string | null;
  realized_net: string | null;
  realized_net_usd: number | null;
  error: string | null;
}

export interface PnlPoint {
  id: number;
  ts: number;
  block: number | null;
  tx_hash: string;
  status: string;
  net_usd: number | null;
  cumulative_usd: number;
}

export interface Snapshot {
  status: EngineStatus;
  counts: Record<string, number>;
  rejections: Record<string, number>;
  realized: RealizedToken[];
  cumulative_net_usd: number;
  opportunities: Opportunity[];
  executions: Execution[];
  pnl: { series: PnlPoint[]; cumulative_net_usd: number };
  config: Record<string, string | number | boolean>;
}
