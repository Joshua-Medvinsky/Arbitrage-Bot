# Overhaul progress

Resume protocol: read this file, `docs/DECISIONS.md` and `git log --oneline` before doing anything else.

| Phase | Status | Notes |
|---|---|---|
| 0. Recon & baseline | done | Old `forge test` fails to compile (4 × arg-count errors in `Integration.t.sol`). Subgraphs return 301. The backrun script fails at import. The old web build passed. `docs/AUDIT.md` covers every section-3 item. |
| 1. Skeleton & tooling | done | uv + pyproject (Python 3.12, web3 8), ruff, mypy, pytest, Makefile. OZ v5.7.0 and forge-std v1.18.0. Removed: dead code, both socket servers, committed `.exe`s, Capacitor and `aave-v3-core`. The 13 overlapping docs are now README + `docs/`. |
| 2. Contract | done | `ArbExecutor` with 16 forge tests (512-run fuzz, attack tests). `BaseFork.t.sol`: 5 fork tests against the real Aave pool and routers. |
| 3. Bot core | done | Config, registry, address-keyed tokens, V2/V3/Aerodrome adapters, costs with L1 fee, optimiser, builder, simulator, guarded sender, store, engine, CLI. |
| 4. Sim harness & hermetic E2E (scenarios 1–8) | done | Real Uniswap V2/V3 bytecode on anvil, fixed timeline. Realised == predicted to the base unit. |
| 5. Fork & paper | done | `rpc-probe`, `doctor`, exact quote accuracy on 23 pools, induced arbitrage via real Aave, paper smoke. Found and fixed Aave's round-up premium. |
| 6. API & dashboard (scenario 9) | done | Read-only FastAPI + WS, React 19 dashboard, Playwright. Tauri v2 sidecar builds and runs (window not screenshot-verified). |
| 7. Mutation checks | done | 8 mutations, all killed. |
| 8. Docs | done | README, ARCHITECTURE, TESTING, SAFETY, AUDIT, DECISIONS (D1–D23). |
| 9. CI | done | `.github/workflows/ci.yml`: `make verify` on push/PR; fork + paper on push, dispatch and weekly. |
| 10. Final verification & report | done | See results below. Branch pushed; draft PR opened. |

## Final results (2026-12-20, Base fork block 73,190,000)

| Check | Result |
|---|---|
| `make verify` from a fresh clone of `origin/overhaul`, run 1 and run 2 | **pass / pass**. Lint and types clean; forge 16/16; unit + integration 45 passed; E2E 20 passed (scenarios 1–8 invariants and expectations, scenario 9 REST/WS + Playwright); 8/8 mutations killed. |
| `make e2e-fork` (`rpc-probe` → `https://mainnet.base.org`) | **pass**. pytest 4/4: doctor, quote accuracy on 23 pools × 3 sizes exact, induced arbitrage, sender refusal. forge fork 5/5. |
| GitHub Actions (ubuntu, run 50752004334) | **pass**. `make verify` 1m48s. Fork + paper job 6m24s on a cold RPC cache: fork pytest 4/4, forge fork 5/5, paper 90 s = 70 head updates / 452 blocks, 444 rejections, 0 executions. |
| `make paper` (150 s, live Base, read-only) | **pass**. 73 head updates covering 750 blocks (150 s of chain time) in 151 s; final lag 1.2 s; 42 RPC failovers; 601 opportunities, all `rejected` (`no_edge` 466, `liquidity_too_low` 115, `below_min_profit` 20); **0 `would_execute`, 0 signed**. |

Fork induced arbitrage (real Aave pool and routers on the fork):

```
SUCCESS  route: USDC->WETH on Aerodrome 0.30% | WETH->USDC on UniswapV3 0.01%
         size 85.395656 USDC | predicted 0.046028 | simulated 0.046028 | realized 0.046028 USDC | gas 459836 | net $0.04
SUCCESS  route: WETH->USDC on UniswapV3 0.05% | USDC->WETH on Aerodrome 0.30%
         size 2.579025 WETH | predicted 0.055982 | simulated 0.055982 | realized 0.055982 WETH | gas 459644 | net $84.30
```

Issues found during final verification, all fixed:
- **Fresh-clone typecheck failure.** `@types/node` was undeclared. The working copy had been masked by a `node_modules` folder above the checkout.
- **Non-reproducible gas.** Wall-clock anvil timestamps made `gasUsed` vary from run to run. The chain now runs on a fixed timeline (DECISIONS D20).
- **Paper run suspended by macOS idle sleep.** The network targets now use `caffeinate`.
