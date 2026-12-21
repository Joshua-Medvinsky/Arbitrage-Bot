# Overhaul progress

Resume protocol: read this file, `docs/DECISIONS.md` and `git log --oneline` before doing anything else.

| Phase | Status | Notes |
|---|---|---|
| 0. Recon & baseline | done | Old `forge test` fails to compile (4 × arg-count errors in `Integration.t.sol`). Subgraphs return 301. The backrun script fails at import. The old web build passed. `docs/AUDIT.md` covers every section-3 item. |
| 1. Skeleton & tooling | done | uv + pyproject (Python 3.12, web3 8), ruff, mypy, pytest, Makefile. OZ v5.7.0 and forge-std v1.18.0. Removed: dead code, both socket servers, committed `.exe`s, Capacitor and `aave-v3-core`. The 13 overlapping docs are now README + `docs/`. |
| 2. Contract | done | `ArbExecutor` with an owner/operator split. 46 forge tests (512-run fuzz, attack and red-team tests, deploy script). `BaseFork.t.sol`: 5 fork tests against the real Aave pool and routers. |
| 3. Bot core | done | Config, registry, address-keyed tokens, V2/V3/Aerodrome adapters, costs with L1 fee, optimiser, builder, simulator, guarded sender, store, engine, CLI. |
| 4. Sim harness & hermetic E2E (scenarios 1–8) | done | Real Uniswap V2/V3 bytecode on anvil, fixed timeline. Realised == predicted to the base unit. |
| 5. Fork & paper | done | `rpc-probe`, `doctor`, exact quote accuracy on 26 pools, induced arbitrage via real Aave, a real gap on untouched historical state, paper smoke. Found and fixed Aave's round-up premium. |
| 6. API & dashboard (scenario 9) | done | Read-only FastAPI + WS, React 19 dashboard, Playwright. Tauri v2 sidecar builds and runs (window not screenshot-verified). |
| 7. Mutation checks | done | 19 mutations; each must fail a named test. All killed. |
| 8. Docs | done | README, ARCHITECTURE, TESTING, SAFETY, AUDIT, BACKTEST, DECISIONS (D1–D32). |
| 9. CI | done | `.github/workflows/ci.yml`: `make verify` on push/PR; fork + paper on push, dispatch and weekly. |
| 10. Final verification & report | done | See results below. Branch pushed; draft PR opened. |
| 11. Independent verification | done | Four review agents (requirements audit, contract red team, real-world bot review, historical backtest). Every finding was reproduced, then fixed or recorded as a decision (D24–D32). See below. |

## Final results (2026-12-21)

| Check | Result |
|---|---|
| `make verify` from a fresh clone of `origin/overhaul`, twice | **pass / pass** at `fe61113`. Lint and types clean; forge 46/46; unit + integration 80; E2E 31 (scenarios 1–9, Playwright, operator run); 19/19 mutations killed. |
| `make e2e-fork` (`rpc-probe` → `https://mainnet.base.org`) | **pass**. pytest 5/5: doctor; quote accuracy on 26 pools × 3 sizes, exact; induced arbitrage via real Aave; a real gap on untouched historical state (block 73,061,495, 4 trades, realised == predicted); sender refusal. forge fork 5/5. |
| `make paper` (150 s, live Base, read-only) | **pass**. 47 head updates covering 752 blocks (150 s of chain time) in 151 s; final lag 1.3 s; 39 RPC failovers; 1,017 opportunities, all `rejected` (`no_edge` 757, `liquidity_too_low` 180, `below_min_profit` 80); **0 `would_execute`, 0 signed**. |
| GitHub Actions | **pass** (run 50896424031). `make verify` 3m54s. Fork + paper 4m20s: fork pytest 5/5 (historical state included), forge fork 5/5, paper 90 s = 450 blocks, 983 rejections, 0 executions. On a cold cache the fork job took 11 min (run 50894143558). |
| Historical backtest (docs/BACKTEST.md) | 43 real arbitrages replayed on exact state: 20 detected (holding $300.30 of the value), 20 correctly rejected ($0.28), 3 three-leg routes missed ($0.01). 22/22 fork executions realised == predicted. Kept after matching the winning priority fees: about **$0.56/day**. |
| Operator walkthrough (README) | Deploy script → `arbbot run` as its own process on a Base fork. It took the gap opened by a 5 WETH swap, and the cold owner received exactly the predicted profit. |

## What the independent verification found

| Reviewer | Found | Outcome |
|---|---|---|
| Requirements audit | 19 gaps, mostly tests that checked less than claimed, plus false doc claims. `make e2e-fork` exited 0 on failure on macOS; skips counted as passes; documented settings were ignored. | Fixed. Scenarios are now checked against an independent on-chain oracle (`sim/oracle.py`), gas and USD against chain balances, and the dashboard while the trade happens. |
| Contract red team | Nothing exploitable by an outsider. 9 lower-severity issues: the hot key had to be the owner, partial fills left tokens behind, renounce stranded funds, and others. | All fixed, including a separate operator key. 27 red-team tests kept. |
| Bot review | 18 real-world failures: lost send responses, dropped transactions, lagging or rate-limited endpoints, stalls, restarts, dust-pool prices, paper double counting. | All fixed; each reproduced by a test in `tests/integration/test_operations.py`. |
| Historical backtest | Detection correct. Sizing far too slow on busy blocks (7–28 s). $10 floor; L1 fee read at the wrong block; missing V3 fee tiers. The economics don't work. | Speed improved about 3× (still not sub-second, see BACKTEST). Floor, L1 fee and fee tiers fixed. Economics recorded honestly. |

Also found while fixing these: RPC URLs (which can hold API keys) could reach stored errors and the dashboard, and the log overlap stalled the bot on forks. Both fixed and tested.
