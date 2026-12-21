# Architecture

```mermaid
flowchart LR
  subgraph chain["Chain (anvil hermetic / anvil fork of Base / live Base read-only)"]
    pools[(DEX pools<br/>Uniswap V2 · V3 · Aerodrome)]
    lender[(Aave V3 pool<br/>or SimFlashLender)]
    exec[ArbExecutor.sol]
    oracle[(GasPriceOracle<br/>0x420…0F)]
  end

  subgraph bot["bot/arbbot (Python)"]
    reg[registry<br/>base.json / registry-local.json]
    eng[engine.py<br/>per-block loop]
    dex[dexes/*<br/>adapters]
    strat[strategy/*<br/>cycles · sizing · costs]
    ex[execution/*<br/>builder · simulator · sender]
    store[(store.py<br/>SQLite)]
    api[api.py<br/>FastAPI REST + WS, read-only]
  end

  ui[frontend<br/>React dashboard<br/>Tauri v2 shell]

  reg --> eng
  eng -- "get_logs (touched pools)<br/>Multicall3 state batch" --> pools
  eng --> dex --> strat --> ex
  ex -- "eth_call simulation" --> exec
  ex -- "signed tx (anvil 31337 only)" --> exec
  exec -- flashLoanSimple --> lender
  exec -- swaps --> pools
  strat -- getL1Fee --> oracle
  eng --> store --> api --> ui
```

## One block, step by step (`bot/arbbot/engine.py`)

1. **Reconcile.** Receipts of transactions sent earlier are checked.
   - Success: realised profit is read from the executor's `ArbExecuted` event. The E2E tests check it against on-chain balance deltas.
   - Revert: recorded as `reverted` with reason `stale_state` and the decoded revert reason. The pair is looked at again at once, because the gap may still be open.
   - No receipt after 300 blocks and unknown to the node: recorded as `dropped`, and its pools are released.
2. **Bootstrap** (first block only).
   - Load the registry and discover pools: factory `getPair`/`getPool` for every allowlisted token pair and fee tier, plus creation logs in hermetic mode.
   - Read the flash premium from the lender (`FLASHLOAN_PREMIUM_TOTAL`).
   - Decide whether the OP-stack L1-fee oracle exists.
   - Pools, pool fees and the premium are re-read every 3,000 blocks (10 minutes), so a long run finds new pools.
3. **Touched pools.** One `eth_getLogs` over every block since the last one asks for the tracked pools' state-changing events (`Sync`; V3 `Swap`/`Mint`/`Burn`). If nothing changed, a poll costs two calls: the head and the logs. The query also re-reads the last 25 blocks, because the node that answers may lag the one that reported the head. After a gap of more than 500 blocks it skips the logs and re-evaluates every pool.
4. **Refresh.** One Multicall3 batch reads reserves, `slot0` and liquidity for all pools.
5. **Evaluate** each two-leg cycle on a touched pair (borrow A → B on pool X → A on pool Y):
   - An RPC error during evaluation keeps the pair queued for the next block.
   - **Filter.** Compute the fee-aware marginal edge. No edge means `no_edge`. A shallow pool means `liquidity_too_low`. No USD price means `no_price`. These rejections are stored only when they change (DECISIONS D16).
   - **Size.** `strategy/sizing.py::optimise_sizes` sizes every surviving cycle at once, in lock-step, with one batched quote per leg and round. It searches the borrow amount over the **real quote function**: V2/Aerodrome-volatile exact integer math, V3 QuoterV2 via `eth_call`, Aerodrome-stable `getAmountOut`. Profit = `out − amount − ceil(amount × premium)`. The search narrows until its bracket is 1 ppm of the size.
   - **Cost.** Gas = `gas × (baseFee + priority)` + `getL1Fee(tx bytes)`, converted to the borrowed token through on-chain pool prices. If gross < gas + `min_profit_usd`, the opportunity is `below_min_profit`.
6. **Execute** the best candidates first, at most one per pool. Weaker routes sharing a pool are recorded as `in_flight`.
   - **Build.** `execution/builder.py` builds typed `Step`s with per-leg `minAmountOut`, and sets `minProfit` = gas cost + `min_profit_usd`.
   - **Simulate.** `execution/simulator.py` makes an `eth_call` of `ArbExecutor.execute` from the owner, plus `eth_estimateGas`. In paper mode there is no deployed executor, so it uses a **state override** that places the executor bytecode at a throwaway address. A revert means `sim_reverted`; no usable answer means `sim_unavailable`, and the pair is asked again on the next block. Costs are then re-checked with the simulated gas and the L1 fee of the real calldata, in paper mode too.
   - **Send.** `execution/sender.py` signs only if the guard allows it (`docs/SAFETY.md`). Paper mode records `would_execute` instead. The transaction hash is computed locally, so a lost response cannot lose track of a sent transaction. A refused send is recorded as `send_failed`.
7. **Status.** The status row is updated: block, pools tracked, RPC health.

All three modes run this same code path:
- `scenario`/hermetic and `fork` construct the engine with a `Sender`.
- `paper` constructs it without one.

## Components

| Path | Role |
|---|---|
| `bot/arbbot/config.py` | `pydantic-settings`, prefix `ARBBOT_`. No import side effects. `public_view()` is the only config the API exposes. |
| `bot/arbbot/chain.py` | web3.py 8 wrapper. `FailoverHTTPProvider` (ordered endpoints, cooldowns, fail over on 429, timeouts, non-JSON answers and lagging nodes, never on reverts). Multicall3 batching. Fewer middlewares (DECISIONS D15). |
| `bot/arbbot/registry.py`, `registry/base.json` | Every Base address in one file, verified on-chain by `arbbot doctor`. Hermetic runs load a generated `registry-local.json` through the same loader. |
| `bot/arbbot/tokens.py` | Tokens keyed by **address**. `symbol()` is for display only. |
| `bot/arbbot/dexes/` | `uniswap_v2.py` (any x·y=k fork with a fee), `uniswap_v3.py` (QuoterV2), `aerodrome.py` (volatile local math, stable on-chain). One interface: discover, refresh, quote, encode a step. |
| `bot/arbbot/strategy/` | `cycles.py` (two-leg routes, marginal edge), `sizing.py` (premium, optimiser), `costs.py` (L2 + L1 gas, net profit, and a price book that uses the deeper of the direct and the WETH route). |
| `bot/arbbot/execution/` | `builder.py` (calldata, slippage), `simulator.py` (eth_call, state override, revert decoding), `sender.py` (the only signer). |
| `bot/arbbot/store.py` | SQLite: `status`, `pools`, `opportunities` (every outcome, with reason) and `executions` (tx, gas, realised profit). `open_readonly()` for the API. |
| `bot/arbbot/api.py` | FastAPI. GET `/api/health`, `/api/status`, `/api/opportunities`, `/api/executions`, `/api/pnl`, `/api/config`. `/ws` pushes a snapshot when the data changes. Serves the built dashboard. |
| `bot/arbbot/cli.py` | `arbbot rpc-probe`, `doctor`, `scenario <name or all>`, `paper`, `scan-once`, `fork-smoke`, `run`, `api`. |
| `contracts/src/ArbExecutor.sol` | `execute(asset, amount, steps, minProfit)` for the owner or its operator key; profit always goes to the owner. Aave `flashLoanSimple` callback with lender and initiator checks. Typed steps: `UniV2Like`, `UniV3` (SwapRouter02), `AerodromeV2`. |
| `contracts/script/Deploy.s.sol` | Deploys the executor. Refuses anything but chain 31337 without the live opt-in. |
| `contracts/src/sim/` | `SimFlashLender` (Aave semantics, round-up premium), `SimMulticall3` and `TestToken`, for the hermetic chain only. |
| `sim/` | `anvil.py` (launcher, fixed timeline), `deploy.py` (official Uniswap artifacts + our contracts), `scenario.py` (YAML scenarios, runner, summaries), `oracle.py` (finds every profitable window from the protocols' own quotes, independently of the bot) and `fork.py` (whale helpers, induced arbitrage on a fork). |
| `frontend/` | React 19 + Vite 8 + TS 7 dashboard: hero PnL, step chart with table view, status tiles, opportunities with reasons, executions, read-only config. Talks only to `api.py`. |
| `frontend/src-tauri/` | Tauri v2 shell. Starts `arbbot api` as a sidecar and opens the dashboard (DECISIONS D18). |

## Data flow to the dashboard

```
engine ──writes──▶ SQLite ──read-only──▶ api.py ──REST + WebSocket──▶ React dashboard (browser or Tauri)
```

The dashboard never reads files, never talks to a chain, and has no write endpoints to call.
