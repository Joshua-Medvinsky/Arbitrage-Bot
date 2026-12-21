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
| 10. Final verification & report | in progress | Fresh-clone `make verify` ×2, `make e2e-fork`, `make paper`, push, draft PR. |
