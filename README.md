# Arbitrage-Bot

A flash-loan arbitrage bot for **Base**, verified end to end **in simulation**.

The bot:
- Watches Uniswap V2-style DEXes (Uniswap V2, SushiSwap V2), Uniswap V3 and Aerodrome.
- Finds two-pool price gaps.
- Sizes each trade against real quotes, and costs it with L2 gas, Base's L1 data fee and the Aave flash-loan premium.
- Executes through an on-chain `ArbExecutor` that borrows from Aave V3 and reverts unless it ends with at least `minProfit`. The bot's key can only trade; profit goes to a separate owner.

> **Status: simulation only.** Every transaction in this repo is sent to a local anvil chain, either hermetic or a fork of Base. Against real Base it only reads. It has never traded real funds.
>
> The tests prove the bot is **correct**: it predicts profit to the base unit, rejects what it should and cannot be drained. They do **not** show it would be **profitable**: a backtest against a day of real Base arbitrage says it would not be ([docs/BACKTEST.md](docs/BACKTEST.md)).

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
# until the pull request is merged, this code is on the `overhaul` branch
git clone --recurse-submodules --branch overhaul git@github.com:Joshua-Medvinsky/Arbitrage-Bot.git
cd Arbitrage-Bot
make setup          # submodules, Python env, npm packages, Playwright Chromium, forge build
make verify         # the full gate: lint, types, forge, pytest, E2E scenarios 1-9, mutations
make dev            # run a hermetic scenario and open the dashboard at http://127.0.0.1:8765
```

## Modes

All modes run the same engine code path. `make setup` installs `arbbot` into the project's own environment, so prefix the commands below with `uv run`.

| Mode | Command | Chain | Signs? |
|---|---|---|---|
| Scenario (hermetic) | `arbbot scenario <name>` / `arbbot scenario all` | fresh local anvil with real Uniswap bytecode | yes, anvil dev keys, chain 31337 |
| Fork | `make e2e-fork`, `arbbot fork-smoke` | anvil fork of Base at a pinned block (real Aave, Uniswap and Aerodrome) | yes, on the fork only (31337) |
| Paper | `make paper`, `arbbot paper --duration 120` | live Base, read-only | **never** |
| Operator | `arbbot run` ([how](#run-it-like-an-operator)) | any local anvil you point it at | yes, on 31337 only |
| Live | `arbbot run` with the live opt-in | Base | off by default; never enabled or tested here |

Other commands:
- `arbbot rpc-probe`: pick a healthy public RPC.
- `arbbot doctor --network base`: verify every registry address on-chain.
- `arbbot api`: serve the dashboard over a database.

### Run it like an operator

`arbbot run` follows a chain by itself: it polls, signs, sends and reconciles. Against a local fork of Base (run `make e2e-fork` once first: it fills the cache for this block, and a cold fork is slow on public RPCs):

```sh
anvil --fork-url https://mainnet.base.org --fork-block-number 73190000 --chain-id 31337   # terminal 1

# terminal 2: anvil's public dev keys. Account 0 is the cold owner, account 1 is the bot's hot key.
cd contracts && AAVE_POOL=0xA238Dd80C259a72e81d7e4664a9801593F98d1c5 \
  EXECUTOR_OWNER=0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266 \
  EXECUTOR_OPERATOR=0x70997970C51812dc3A010C7d01b50e0d17dc79C8 \
  forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --broadcast \
  --private-key 0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80   # prints ArbExecutor 0x...
cd .. && ARBBOT_PRIVATE_KEY=0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d \
  uv run arbbot run --rpc http://127.0.0.1:8545 --executor 0x...
```

At start it checks that the executor is real, borrows from the right Aave pool and accepts this key. It then takes whatever that block offers and waits for the next gap, so swap a few WETH on one DEX to open one. `tests/e2e/test_operator_run.py` does exactly this on the hermetic market, and `arbbot fork-smoke` does it on the fork in one command.

## Safety model (summary of [docs/SAFETY.md](docs/SAFETY.md))

- **One signer.** `execution/sender.py` is the only code that signs.
  - By default it signs only for chain id **31337**, only over **loopback** RPCs, and with a constant chain id. Every local chain, the Base fork included, is started with `--chain-id 31337`.
  - Paper mode has no signer.
  - Real-network signing needs `ARBBOT_MODE=live` **and** `ARBBOT_LIVE=I_ACCEPT_REAL_FUNDS_RISK`. It is then limited by a per-trade cap ($1,000 by default) and a cumulative-loss kill switch ($25).
  - Tests cover the refusals, the cap and the kill switch. The live path itself has never been switched on.
- **The contract.**
  - Only the owner and its operator (the bot's hot key) can trade. Only the owner can rescue funds or change keys.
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
| Mutation check (19 deliberate bugs, each must fail a named test) | `make mutation-check` | no |
| Everything above, from setup | `make verify` | only to download dependencies |
| Base fork: doctor, exact quote accuracy on every WETH/USDC, WETH/cbBTC and WETH/cbETH pool, induced arbitrage via real Aave | `make e2e-fork` | public RPC (read) |
| Paper: follow live Base for 150 s, never sign | `make paper` (`PAPER_S=…`) | public RPC (read) |

Sample hermetic result (scenario 1, two V2 DEXes with a ~2% gap):

```
SUCCESS  detected@block 31  route: WETH->USDC on SushiV2 0.30% | USDC->WETH on UniV2B 0.30%
         size 3.416019 WETH | predicted 0.023480 | simulated 0.023480 | realized 0.023480 WETH | gas 354176 | net $70.33
```

## Repository layout

```
bot/arbbot/       engine, adapters, strategy, execution, store, API, CLI, registry/base.json
contracts/        ArbExecutor.sol, deploy script, hermetic helpers (src/sim), forge tests (+ test/fork)
sim/              anvil launcher, deploy (official Uniswap artifacts), YAML scenarios, window oracle, fork helpers
frontend/         React 19 dashboard, Playwright test, Tauri v2 shell (src-tauri)
tests/            unit, integration, e2e, fork, paper
scripts/          mutation_check.py
docs/             ARCHITECTURE, TESTING, SAFETY, AUDIT (of the old code), DECISIONS, OVERHAUL_PROGRESS
```

## Known limitations

- **It would not make money as built.** [docs/BACKTEST.md](docs/BACKTEST.md) replays a day of real Base arbitrage:
  - On exact historical state the engine found every real arbitrage within its scope worth more than $0.40, and realised exactly its prediction through the real Aave pool.
  - The $289/day available on its pools is almost all same-block backrunning, won by bots paying up to 272 gwei.
  - Matching those bids with a 5 bps flash loan and about 485k gas would have kept **$0.56 per day**.
  - Paper runs against live Base found nothing profitable, which is what that rate predicts.
- **Slow on busy blocks.** Sizing every candidate still takes seconds (20 s for a whole-market evaluation on one busy historical block) because Uniswap V3 quotes go through QuoterV2 on the RPC. Gaps a poller can see last 0.2–2 s. Local V3 math would fix this.
- **Two-leg cycles only.** Aave is the only flash-loan source. Aerodrome Slipstream and Uniswap V4 are not supported.
- **Aerodrome is tested only on the fork.** The hermetic chain has Uniswap V2 ×2 and V3.
- **Reacts to included blocks.** It does not use Flashblocks preconfirmations.
- **The Tauri app is not self-contained.** Its sidecar runs `uv run arbbot api` from a checkout (`ARBBOT_HOME`). Its native window was not screenshot-verified; the same page is verified by Playwright in Chromium.
- **Public RPCs are shared and rate-limited.** A cold-cache fork run can hit an upstream timeout; rerun it, and later runs hit Foundry's RPC cache. Paper mode relies on failover between free endpoints.
