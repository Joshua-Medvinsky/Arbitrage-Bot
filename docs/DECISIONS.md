# Decision log

Each entry: context → options → choice → reason. Newest last.

## D1. Working directory
- **Context:** the brief says to work in `~/Documents/Arbitrage-Bot`. On this (case-insensitive) Mac that path already exists as `~/Documents/arbitrage-bot`, an unrelated July-2025 prototype (`script.py`, `.env.example`) that is *not* a git clone.
- **Options:** clone over it / move it / clone elsewhere.
- **Choice:** leave it untouched; clone to `~/Documents/Arbitrage-Bot-overhaul`.
- **Reason:** never overwrite files we did not create; a different folder is fully reversible.

## D2. web3.py major version
- **Context:** the brief says web3.py v7; PyPI's current stable is **8.0.0** (checked 2026-12-20).
- **Choice:** target web3 `>=8,<9`. Rule 8 of the brief (use current stable versions) wins over the hint.

## D3. Aave dependency
- **Context:** `aave/aave-v3-core` is archived on GitHub (`archived: true`). We only need two interfaces.
- **Options:** switch to `aave-dao/aave-v3-origin` submodule / vendor the interfaces.
- **Choice:** remove the submodule; vendor `IAaveV3Pool.flashLoanSimple`, `FLASHLOAN_PREMIUM_TOTAL` and `IFlashLoanSimpleReceiver` in `contracts/src/interfaces/IAaveV3Pool.sol`.
- **Reason:** smallest surface, no archived code, and the real pool is exercised in fork tests anyway.

## D4. Contract design (`ArbExecutor`)
- Owner-only `execute(asset, amount, steps, minProfit)`; Aave V3 `flashLoanSimple`; callback requires `msg.sender == pool` **and** `initiator == address(this)`.
- Typed `Step` structs (`UniV2Like`, `UniV3` via SwapRouter02, `AerodromeV2`), no string dispatch.
- Swap output measured by balance delta (not router return value); exact approvals reset to 0 after each swap.
- Profit is sent to the owner at the end of every trade, so the contract holds nothing between trades.
- `Ownable2Step` (OZ v5.7) to avoid fat-fingered ownership transfers.
- Solidity 0.8.28, `evm_version = cancun` (Base supports Cancun since Ecotone), `transient` storage for the premium reported in the event.

## D5. Flash-loan sources
- **Choice:** Aave V3 only. Balancer V2 (0-fee) flash loans are listed as a future enhancement.
- **Reason:** one well-tested source covers every scenario in the brief; a second source doubles callback surface for no test benefit now.

## D6. Hermetic flash lender
- **Context:** deploying a real Aave V3 market locally needs an addresses provider, reserves, aTokens, oracles and configurator wiring.
- **Choice:** `contracts/src/sim/SimFlashLender.sol` reproduces the semantics a receiver sees: premium = `ceil(amount × bps / 10_000)`, funds sent before the callback, `initiator = msg.sender`, and amount + premium pulled afterwards. The **real** Aave pool is exercised in fork mode.
- **Correction (Phase 5):** this entry first said the premium is rounded half-up (`percentMul`). The fork run showed the deployed Base pool (revision 12) rounds **up**: amount 84,542,127 → premium 42,272. `SimFlashLender`, `flash_premium()` and the forge tests now use ceil. `BaseFork.t.sol::test_aavePremiumRoundsUp` pins it, and mutation `premium_rounding` proves the unit test notices.

## D7. Synchronous web3.py, not AsyncWeb3
- **Context:** the target sketch names `AsyncWeb3`.
- **Choice:** synchronous `Web3`.
- **Reason:** the engine is one per-block loop. Each block costs one `get_logs`, one Multicall3 batch for every pool's state, then a handful of quotes and an `eth_call` simulation for the few cycles that pass the filters. Nothing waits on independent I/O that async would overlap. Paper mode keeps up with 200 ms Base blocks (see D16) without it. Sync code is simpler to read, to test and to reason about for nonces.

## D8. Every local chain, fork included, runs with chain id 31337
- **Choice:** both the hermetic anvil and the Base fork are started with `--chain-id 31337`. `Sender` signs with the constant `LOCAL_CHAIN_ID`, never with whatever the RPC reports.
- **Reason:** this is how the code tells "a fork we started" from "a real network". It works without trusting the RPC: a transaction signed for 31337 is invalid on Base (8453) even if a misconfigured URL pointed there. The sender also requires every configured endpoint to be loopback (`127.0.0.1`, `localhost`, `::1`) and re-checks the chain id before every send.

## D9. No `anvil --optimism`; a constant L1 fee in hermetic runs
- **Context:** the brief suggests `--optimism` so OP-stack gas behaves like Base.
- **Evidence:** on anvil 1.5.1, `anvil --optimism` has **no code** at the GasPriceOracle predeploy `0x420…000F` (`eth_getCode` = `0x`), so `getL1Fee` cannot be called there anyway.
- **Choice:** the bot decides at bootstrap whether the oracle exists. If it does (fork and paper: real Base state), every gas estimate adds `getL1Fee(calldata)`. The transaction envelope (~100 bytes) is left out; the whole L1 fee is under 1% of a trade's cost at current prices. If not (hermetic), it adds the constant `ARBBOT_FALLBACK_L1_FEE_WEI` (default 2e10 wei). Mutation `cost_drop_l1_fee` proves the tests notice if the term is dropped.

## D10. Real Uniswap bytecode from npm, not committed
- **Choice:** `sim/package.json` pins `@uniswap/v2-core`, `v2-periphery`, `v3-core`, `v3-periphery` and `swap-router-contracts`. `package-lock.json` is committed. `make setup` runs `npm ci` there, and `sim/deploy.py` deploys the official compiled artifacts.
- **Reason:** the brief asks for real protocol bytecode. Committing build artifacts would reintroduce binaries.

## D11. Aerodrome only in fork mode; Slipstream not supported
- **Context:** Aerodrome's contracts are a Foundry project with their own dependency tree, and they do not ship npm artifacts. Building them from source for the hermetic chain was not attempted.
- **Choice:** the hermetic market uses two Uniswap V2 deployments ("SushiV2", "UniV2B") and Uniswap V3. Aerodrome V2 (volatile and stable) is covered on the Base fork: doctor checks factory/router wiring, quote accuracy is tested against `pool.getAmountOut`, and the induced-arbitrage test dumps WETH on Aerodrome and arbitrages it against Uniswap V3 through the real Aave pool. Aerodrome Slipstream (concentrated liquidity) is not supported. Its pools are ignored.

## D12. Slippage: per-leg minimum plus `minProfit`; `race_lost` accepts either revert
- **Choice:** each leg gets `minAmountOut = quote × (1 − ARBBOT_STEP_SLIPPAGE_BPS)` (default 100 bps), and the whole trade gets `minProfit` = the profit the bot requires. The contract reverts unless the final balance after repaying the lender is at least start + `minProfit`.
- **Consequence for scenario 5 (`race_lost`):** when a competitor moves the pool first, the transaction reverts in the router (`INSUFFICIENT_OUTPUT_AMOUNT`) or in the executor (`StepOutputTooLow` or `InsufficientProfit`), depending on which guard trips first. All three mean the bot lost only gas. The scenario accepts any of them (`revert_reason_any_of`) and asserts the loss is ≤ gas.

## D13. No backrunning; event-driven re-quoting; no Flashblocks
- **Context:** Base has no public mempool (sequencer only), so the old backrun idea cannot work there.
- **Choice:** each poll, the engine asks for the state-changing events of every tracked pool since the last block it processed, in one `eth_getLogs`. These are `Sync` for V2-style and Aerodrome pools, and `Swap`/`Mint`/`Burn` for V3. If any pool was touched, it refreshes pool state with one Multicall3 batch and re-evaluates only the cycles on touched pairs.
- **Flashblocks** (200 ms preconfirmations) were not attempted, and no Flashblocks endpoint was probed. The free endpoints in the list are plain JSON-RPC, and the brief allows Flashblocks only on an endpoint verified to serve them. The bot therefore reacts to included blocks. That is fine for proving correctness, and a known limit for competing (`docs/SAFETY.md`, "What going live would take").
- The bot only arbitrages state that is already on-chain. It never orders its transaction relative to someone else's pending transaction (no sandwiching or front-running).

## D14. Two-leg cycles only
- **Choice:** routes are borrow A → B on pool X → A on pool Y, for every pair of pools sharing a token pair. Three-leg cycles (optional in the brief) are not implemented.
- **Reason:** two legs cover every required scenario. Three legs grow the search space cubically per block and need a different sizing search.

## D15. RPC failover, and three web3 middlewares removed
- **Context:** paper mode against free public RPCs first managed 1 block in 452 s. It was rate-limited (429), and web3.py's default `validation` middleware issued 2 `eth_chainId` calls per `eth_call` (45 per block).
- **Choice:**
  - `FailoverHTTPProvider` tries endpoints in the configured order and skips any in a 3 s cooldown. It fails over on HTTP errors, timeouts and endpoint-specific JSON-RPC errors (rate limit, "block not found" or "header not found" from a lagging node). It never fails over on a revert (code 3), because a revert is the answer, not an outage.
  - `validation`, `ens_name_to_address` and `gas_price_strategy` middlewares are removed.
  - The base fee and the L1 fee are fetched once per block.
- **Safety note:** removing `validation` is safe for signing because `Sender` signs with its own constant chain id and re-queries the RPC chain id before every send (D8).

## D16. Paper mode at 200 ms blocks: block ranges and quiet rejections
- **Context:** Base now produces a block every 200 ms (1,000 blocks in 200 s, measured).
- **Choices:**
  - Each poll covers *every* block since the last one with one `get_logs` range. Paper mode does not try to wake up for each block.
  - "Quiet" rejections: rejections made before sizing (`no_edge`, `liquidity_too_low`, `no_price`) are stored only when the reason for that route changes. Sized rejections (`below_min_profit`, `sim_reverted`, …) are always stored.
  - A pair whose fee-less mid-price gap is below `record_min_gap_bps` (10 bps) is not recorded at all.
- **Reason:** at 5 blocks/s, writing a `no_edge` row per route per block would add tens of thousands of identical rows per minute without information.

## D17. Dashboard rewritten; TypeScript 7 with Oxlint; no chart library
- **Choice:** new React 19 + Vite 8 + TypeScript 7 app. The old React 18/Tailwind/Capacitor/axios/socket.io code and its fake-data servers were deleted.
  - **Lint:** Oxlint, because typescript-eslint supports TypeScript < 6.1 only and TS 7 is current. `tsc --noEmit` does the type-checking.
  - **Charts:** the PnL chart is hand-written SVG (step line, crosshair tooltip, keyboard navigation, data table) using a palette checked with the dataviz validator, instead of a chart dependency.
  - **Capacitor/mobile** removed (allowed by the brief).
- **Read-only:** the API has only GET endpoints plus a WebSocket that pushes snapshots. It opens SQLite with `mode=ro`. The config view shows `Settings.public_view()`, which has no key and no RPC URLs. Nothing in the UI can start trading or change limits.

## D18. Tauri v2 sidecar runs the checkout through `uv`
- **Choice:** `frontend/src-tauri` is Tauri 2.13 with a sidecar `binaries/arbbot-api-<target>`. The sidecar is a small shell wrapper that runs `uv run --project <repo> arbbot api --static <repo>/frontend/dist`. The repo root comes from `ARBBOT_HOME` or from walking up from the app. The Rust side waits for the port, then opens the window on `http://127.0.0.1:8765/`.
  - **Exit handling:** the child is killed on exit. The API also exits on its own when its parent dies (`ARBBOT_PARENT_PID` watchdog), because SIGKILL of the app skips Tauri's exit hook.
- **Trade-off:** the `.app` is not self-contained. It needs `uv` and a checkout. Freezing Python + web3 into a single binary (PyInstaller/Nuitka) is a separate project, and the brief bounds the Tauri effort.
- **Verified:** `cargo build` and the bundled `arbbot.app` (10.5 MiB) start the sidecar, and the API answers within 2–3 s. After SIGKILL of the app, the sidecar exits and the port is freed. The native window itself could not be screenshotted (macOS screen-capture permission denied), so its rendering is unverified. The same page is verified in Chromium by Playwright.

## D19. Zero tolerance for realised vs predicted profit
- **Choice:** hermetic and fork tests assert realised == simulated == predicted, to the base unit, whenever no earlier transaction in the same block touched the route's pools.
- **Reason:** V2 legs are quoted with an exact integer replica of `getAmountOut`, V3 legs with the protocol's own QuoterV2, and the premium with the deployed pool's rounding. Any difference is a bug, and the 1-unit premium rounding bug (D6) is how this policy paid off. When an earlier transaction in the block moved the pools, the bot could not have seen that state, so the test asserts realised ≥ `minProfit` instead.

## D20. Deterministic hermetic chain: fixed base fee and timeline
- **Choice:** hermetic anvil starts at genesis timestamp 2026-01-01T00:00:00Z with a 2 s block interval (`anvil_setBlockTimestampInterval`). The base fee is pinned at 0.1 gwei before every block.
- **Reason:** with wall-clock timestamps, whether two blocks shared a second decided whether Uniswap V2/V3 wrote their price-oracle slots, which moved `gasUsed` by up to ~70k between runs. A drifting EIP-1559 base fee would do the same to costs. With both fixed, two full runs produce identical gas and transaction hashes (`tests/integration/test_local_chain.py::test_hermetic_chain_runs_on_a_fixed_timeline`).

## D21. Size optimiser converges by tolerance
- **Choice:** geometric then linear grid search over the real quote function, narrowing the bracket for up to 8 rounds. It stops when the bracket is within 1 ppm of the best size.
- **Reason:** a fixed 4 rounds left about $0.003 versus brute force in the unit test. The tolerance rule stops early on easy cases. 1 ppm is the width of the final size bracket; the tests require the resulting profit to be within 0.01% of brute force.

## D22. Layout differences from the sketch in the brief
- `sim/scenario.py` (runner + scenario loader) instead of `sim/runner.py`. `dexes/uniswap_v2.py` covers every V2-like DEX. Registry loader `bot/arbbot/registry.py` with data in `bot/arbbot/registry/base.json`.
- The hermetic deploy writes `registry-local.json` next to each run's database rather than into the package: runs are independent and parallel-safe, and nothing generated lands in the source tree. The bot reads it with the same `load_registry()` as `base.json`.
- `contracts/script/Deploy.s.sol` exists for operators and refuses real networks without the opt-in phrase. The scenario and fork harnesses still deploy from Python (`sim/deploy.py`, `sim/fork.py`).

## D23. Tooling details
- **httpx2** in the dev group: current Starlette's `TestClient` warns on `httpx` and supports `httpx2`.
- **`forge lint`** covers production sources only. Tests cast bounded values on purpose, and `test/mocks/Malicious.sol` ignores return values on purpose, because it is the attacker.
- **ruff** excludes the vendored submodules (`contracts/lib`).
- **CI** (`.github/workflows/ci.yml`): `make verify` runs on every push and PR. The fork and paper tier runs on pushes, manual dispatch and a weekly schedule, but not on PRs, to be a polite client of free public RPCs and so a public RPC hiccup cannot block a PR.

## D24. The bot signs with an operator key, not the owner's
- **Context:** the adversarial review pointed out that `onlyOwner` forced the hot key to own the contract, so profits piled up on it and a thief could take everything.
- **Choice:** `execute()` accepts the owner or an `operator` set at deployment. Everything else stays with the owner, and profit always goes to the owner.
- **Trade-off:** 2,100 gas per trade for the extra storage read.

## D25. A partly filled middle step reverts
- **Context:** Uniswap V3 fills only part of a swap when liquidity runs out. The unsold rest stayed in the executor while the trade reported success.
- **Choice:** revert with `InputNotFullySpent`. A few unusual trades that would still have been profitable are given up in exchange for "nothing is left behind" being true.

## D26. Tests check against an independent oracle
- **Context:** an audit made the engine ignore a whole token pair, start late and under-report gas by 10x. The scenarios still passed, because they compared the bot with its own records.
- **Choice:** `sim/oracle.py` derives the profitable windows from the protocols' own quotes. Gas and net USD are compared with chain balances. Those three breaks are now mutations.

## D27. What happens when the network misbehaves
- Sent transactions are tracked by a locally computed hash. No answer counts as "maybe sent". After 300 blocks without a trace the transaction is `dropped`.
- Every log query overlaps the previous one by 25 blocks (never reaching behind the first block the bot saw, which on a fork would hit the upstream RPC), and with several endpoints the serving node's head is checked first. This costs one extra call per poll.
- A pair whose evaluation failed on an RPC error, whose simulation got no answer, or whose trade reverted is evaluated again on the next block.
- Reorgs are not handled specially. Base's sequencer reorgs are rare, and `minProfit` protects a trade that lands on different state.

## D28. USD values steer limits, not only the display
- **Context:** the brief wants USD for display only.
- **Choice:** profit is computed and enforced in the borrowed token's own units. USD, from on-chain pools, is used for the display **and** for limits people think about in dollars: minimum profit, size bounds, the liquidity floor, the live cap and the kill switch.
- **Safeguard:** the price comes from the deeper of the direct pool and the route through WETH, so a dust pool cannot set it. Someone who moves a deep pool can still skew a limit for a moment, but never `minProfit`.

## D29. Settings names and RPC throttling
- `BASE_RPC_URL` and `BASE_RPC_URLS` work with or without the `ARBBOT_` prefix, from the environment or `.env`.
- anvil's `--compute-units-per-second` is left at its default (330). Retries and backoff are set explicitly.

## D30. An unreachable network is a failure
- **Context:** `make e2e-fork` and `make paper` used to exit 0 when no endpoint was healthy, which CI showed as green. On macOS, `make` 3.81 also hid a failed pytest behind a passing `forge test`.
- **Choice:** both now fail.

## D31. All candidates are sized together
- **Context:** the historical backtest measured `evaluate()` at 7–28 s on blocks with an open gap, because each cycle's size search made its own 16 round trips. Gaps a block poller can see last 0.2–1.8 s.
- **Choice:** every cycle that passes the cheap filters is sized in lock-step, sharing one batched quote per leg and round. Batches are split to stay under endpoints' `eth_call` gas caps. Decisions are unchanged (`test_all_cycles_are_sized_together_with_the_same_results`).
- **Still not enough:** 20 s for a whole-market evaluation on one busy block, because V3 quotes go through QuoterV2. Local V3 math is the next step (docs/BACKTEST.md).

## D32. Minimum borrow of $1
- **Context:** real arbitrages on Base are often sized at $4–9. The $10 floor rejected them as "no size is profitable".
- **Choice:** $1, and the rejection reason states the range that was searched.
