# Arbitrage-Bot

A flash-loan arbitrage bot for **Base**, verified end to end **in simulation**.

The bot:
- Watches Uniswap V2-style DEXes (Uniswap V2, SushiSwap V2), Uniswap V3 and Aerodrome.
- Finds two-pool price gaps.
- Sizes each trade against real quotes, and costs it with L2 gas, Base's L1 data fee and the Aave flash-loan premium.
- Executes through an on-chain `ArbExecutor` that borrows from Aave V3 and reverts unless it ends with at least `minProfit`.

> **Status: simulation only.** Every transaction in this repo is sent to a local anvil chain, either hermetic or a fork of Base. Against real Base it only reads. It has never traded real funds.
>
> The tests prove the bot is **correct**: it predicts profit to the base unit, rejects what it should and cannot be drained. They do **not** prove it would be **profitable**. In read-only runs against live Base it found no profitable opportunity. See [Known limitations](#known-limitations).

```
             ┌───────────────────────── bot/arbbot ─────────────────────────┐
 Base / fork │ engine: get_logs(touched pools) → Multicall3 refresh          │
 / anvil ───▶│   → cycles → size (real quotes) → costs (L2 + L1 + premium)   │──▶ SQLite ──▶ api.py ──▶ React dashboard
             │   → simulate (eth_call) → guarded send (anvil 31337 only)     │    (read-only REST + WS)  (browser / Tauri v2)
             └──────────────────────────────┬───────────────────────────────┘
                                            ▼
                           ArbExecutor.sol ──flashLoanSimple──▶ Aave V3 ──▶ DEX routers
```

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start

Requirements: [Foundry](https://getfoundry.sh) 1.5+, [uv](https://docs.astral.sh/uv/), Node 24 and git. No API keys: the fork and paper tiers use free public Base RPCs.

```sh
git clone --recurse-submodules git@github.com:Joshua-Medvinsky/Arbitrage-Bot.git
cd Arbitrage-Bot
make setup          # submodules, Python env, npm packages, Playwright Chromium, forge build
make verify         # the full offline gate: lint, types, forge, pytest, E2E scenarios 1-9, mutations
make dev            # run a hermetic scenario and open the dashboard at http://127.0.0.1:8765
```

## Modes

All modes run the same engine code path.

| Mode | Command | Chain | Signs? |
|---|---|---|---|
| Scenario (hermetic) | `arbbot scenario <name>` / `arbbot scenario all` | fresh local anvil with real Uniswap bytecode | yes, anvil dev keys, chain 31337 |
| Fork | `make e2e-fork`, `arbbot fork-smoke` | anvil fork of Base at a pinned block (real Aave, Uniswap and Aerodrome) | yes, on the fork only (31337) |
| Paper | `make paper`, `arbbot paper --duration 120` | live Base, read-only | **never** |
| Live | `arbbot run` with `ARBBOT_MODE=live` | Base | off by default; never enabled or tested here |

Other commands:
- `arbbot rpc-probe`: pick a healthy public RPC.
- `arbbot doctor --network base`: verify every registry address on-chain.
- `arbbot api`: serve the dashboard over a database.

## Safety model (summary of [docs/SAFETY.md](docs/SAFETY.md))

- **One signer.** `execution/sender.py` is the only code that signs.
  - By default it signs only for chain id **31337**, only over **loopback** RPCs, and with a constant chain id. Every local chain, the Base fork included, is started with `--chain-id 31337`.
  - Paper mode has no signer.
  - Real-network signing needs `ARBBOT_MODE=live` **and** `ARBBOT_LIVE=I_ACCEPT_REAL_FUNDS_RISK`, plus a per-trade cap and a cumulative-loss kill switch.
  - Tests prove every other combination is refused.
- **The contract.**
  - Owner-only.
  - The flash-loan callback checks both lender and initiator.
  - Per-leg `minAmountOut` and a whole-trade `minProfit`.
  - Exact approvals reset to 0.
  - Profit is swept to the owner every trade.
- **Tokens are identified by address**, never by symbol.
- **Backrun or arbitrage only.** No sandwiching, no front-running.

## Testing

Details: [docs/TESTING.md](docs/TESTING.md).

| Tier | Command | Needs network |
|---|---|---|
| Lint + types | `make lint` | no |
| Contracts + unit + integration | `make test` | no |
| Hermetic E2E, scenarios 1–9 (9 = API + Playwright) | `make e2e` | no |
| Mutation check (8 mutations, all must be killed) | `make mutation-check` | no |
| Everything above, from setup | `make verify` | no |
| Base fork: doctor, exact quote accuracy on 23 pools, induced arbitrage via real Aave | `make e2e-fork` | public RPC (read) |
| Paper: follow live Base for 150 s, never sign | `make paper` (`PAPER_S=…`) | public RPC (read) |

Sample hermetic result (scenario 1, two V2 DEXes with a ~2% gap):

```
SUCCESS  detected@block 31  route: WETH->USDC on SushiV2 0.30% | USDC->WETH on UniV2B 0.30%
         size 3.416019 WETH | predicted 0.023480 | simulated 0.023480 | realized 0.023480 WETH | gas 354176 | net $70.33
```

## Repository layout

```
bot/arbbot/       engine, adapters, strategy, execution, store, API, CLI, registry/base.json
contracts/        ArbExecutor.sol, hermetic helpers (src/sim), forge tests (+ test/fork)
sim/              anvil launcher, deploy (official Uniswap artifacts), YAML scenarios, fork helpers
frontend/         React 19 dashboard, Playwright test, Tauri v2 shell (src-tauri)
tests/            unit, integration, e2e, fork, paper
scripts/          mutation_check.py
docs/             ARCHITECTURE, TESTING, SAFETY, AUDIT (of the old code), DECISIONS, OVERHAUL_PROGRESS
```

## Known limitations

- **No evidence of profitability.** Paper runs against live Base end with zero `would_execute`. The latest 150 s run covered 750 blocks and recorded 601 rejected opportunities, each with its reason. Simple two-pool gaps on Base's main pools appear to be closed within the block by faster bots. Competing would need lower latency (own node, Flashblocks, private submission), more venues and multi-hop routes. That is new work with unknown results. [docs/SAFETY.md §6](docs/SAFETY.md#6-what-going-live-would-take) lists what going live would take.
- **Two-leg cycles only.** Aave is the only flash-loan source. Aerodrome Slipstream and Uniswap V4 are not supported.
- **Aerodrome is tested only on the fork.** The hermetic chain has Uniswap V2 ×2 and V3.
- **Reacts to included blocks.** It does not use Flashblocks preconfirmations.
- **The Tauri app is not self-contained.** Its sidecar runs `uv run arbbot api` from a checkout (`ARBBOT_HOME`). Its native window was not screenshot-verified; the same page is verified by Playwright in Chromium.
- **Public RPCs are shared and rate-limited.** A cold-cache fork run can hit an upstream timeout; rerun it, and later runs hit Foundry's RPC cache. Paper mode relies on failover between free endpoints.
