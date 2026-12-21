# Testing

There are four tiers. The hermetic tests need no network once `make setup` has downloaded the dependencies. The fork and paper tiers read from Base but never write to it (`docs/SAFETY.md`).

| Tier | Command | Network | What it proves |
|---|---|---|---|
| Hermetic | `make verify` (or `make test`, `make e2e`) | only for `make setup` | Contract, math, engine, API and dashboard are correct against real Uniswap bytecode on a local anvil. The tests have teeth (mutations). |
| Fork | `make e2e-fork` | free public Base RPC (read-only, to fork) | Every registry address is right. Quotes match the protocols exactly. The bot arbitrages through the **real** Aave pool and real routers on a fork. |
| Paper | `make paper` | free public Base RPC (read-only) | The engine keeps up with live 200 ms Base blocks, records what it sees, and never signs. |
| CI | `.github/workflows/ci.yml` | GitHub runners | `make verify` on every push and PR. Fork + paper on pushes, dispatch and weekly. |

Prerequisites: Foundry 1.5.x, uv, Node 24 and git. `make setup` installs everything else: submodules, the Python env, npm packages for the sim artifacts and the dashboard, Playwright Chromium, and `forge build`.

## 1. `make verify`

It runs, in order:

1. `make setup`
2. `make lint`: ruff, ruff format, mypy (`check_untyped_defs` on `arbbot` and `sim`), `forge fmt --check`, `tsc --noEmit` and Oxlint.
3. `make test`: `forge build` and `forge test` (non-fork), then pytest `tests/unit` and `tests/integration`.
4. `make e2e`: scenarios 1–8 plus scenario 9 (API + dashboard + Playwright). This builds the dashboard first. It also runs the operator test: deploy script, then `arbbot run` as its own process.
5. `make mutation-check`

### Contract tests (`contracts/test/`, 46 tests)

`ArbExecutor.t.sol` (16), `RedTeam.t.sol` (27, from an adversarial review: reentrancy, over-pulling, odd tokens, hostile routers, the owner/operator split) and `Deploy.t.sol` (3). The main groups:

- **Behaviour:**
  - Exact profit is paid to the owner.
  - Aave-style round-up premium.
  - Losing routes revert.
  - `minProfit` boundary: below it reverts, exactly at it succeeds.
  - Per-step `minAmountOut`.
  - Idle balance is not counted as profit.
  - `onlyOwner` on execute and rescue.
  - Malformed routes are rejected.
- **Attacks:**
  - A foreign flash loan naming the executor.
  - A direct callback.
  - A direct callback trying to spend idle funds.
  - A greedy router.
- **Fuzz:** `testFuzz_neverLosesFunds`, 512 runs over random reserves and sizes. Either the owner ends with ≥ start + `minProfit`, or the call reverts.

### Python unit tests (`tests/unit`)

- **Exact math vectors:**
  - Uniswap V2 `getAmountOut` against a hand-computed vector.
  - Aerodrome volatile math against V2: shallow reserves expose the 2-unit rounding difference.
  - V3 virtual reserves.
  - Flash premium rounding.
- **Strategy:**
  - The size optimiser's profit is within 0.01% of a brute-force search on random markets. Sizing all cycles together gives the same results as one at a time, in at most one batch per leg and round.
  - Cycle enumeration.
  - Costs: the L2 gas, L1 fee and premium terms, and their signs.
  - The price book.
- **Safety:** token identity by address, the full send-guard matrix, the live cap and kill switch, `.env` loading, and no RPC keys in errors.
- **Data:** registry loading, the store (including `realized_summary`), revert decoding, and slippage.

### Integration (`tests/integration`, local anvil)

- `test_local_chain.py`:
  - Adapter quotes equal real router swaps, including a V3 swap that crosses ticks.
  - The sender signs on 31337 and refuses after the node switches to 8453.
  - Paper mode has no signer.
  - The CLI runs a scenario end to end.
  - The chain runs on a fixed timeline (DECISIONS D20).
- `test_operations.py` (what goes wrong in real operation; each reproduces a bug found in review):
  - Lost send responses, dropped transactions, refused sends, two sends in one block, restarts with a pending transaction.
  - Lagging nodes, null blocks, non-JSON answers, RPC errors mid-evaluation, stalls longer than the `eth_getLogs` limit.
  - Dust pools and stable pools in the price book, trades exactly at the cap.
  - Paper mode: one gap counted once, measured gas, outages told apart from reverts.
- `test_api.py`:
  - REST contract.
  - The WebSocket pushes a snapshot on connect and another when the engine writes.
  - Writes are refused (405, and a read-only SQLite handle).
  - A missing database is reported as 503.

### Hermetic E2E scenarios (`sim/scenarios/*.yaml`, `tests/e2e/test_scenarios.py`)

Each scenario starts a fresh anvil. It deploys WETH9, two Uniswap V2 factory+router pairs ("SushiV2" and "UniV2B"), Uniswap V3 (factory, NonfungiblePositionManager, SwapRouter02, QuoterV2) from the official npm artifacts, a 5 bps Aave-semantics flash lender, Multicall3 and `ArbExecutor`. It seeds pools, then runs the **real engine** block by block while the runner injects whale or competitor transactions.

Every scenario is first checked against invariants that must hold for any market:
- Every opportunity has a terminal status, and every rejection has a machine-readable reason.
- No transaction is sent unless the simulation passed.
- The executor holds no leftover borrowed tokens.
- Token profit in the DB equals the on-chain balance deltas, and gas in the DB equals the ETH that left the account, both exactly.
- Net USD in the DB agrees with a valuation made only from chain balances.
- **Every profitable window has a row.** `sim/oracle.py` works out which windows existed at each block from the protocols' own quotes, sharing no code with the bot. A window the engine never recorded fails the test.

Then each scenario's own expectations are checked:

| # | Scenario | Asserts |
|---|---|---|
| 1 | `profitable_v2_v2` | Executed in the same block the gap appeared (measured from the oracle, not from when the bot noticed), executed via flash loan, realised > 0, and realised == simulated == predicted to the base unit. |
| 2 | `profitable_v3_v2` | Same as 1, with the V3 leg quoted by QuoterV2. |
| 3 | `gap_below_costs` | No transaction (owner nonce unchanged), and the opportunity is stored as `below_min_profit`. |
| 4 | `thin_liquidity` | The $600 pool is rejected as `liquidity_too_low`. The shallow-but-eligible pool trades at a small optimal size, never at a loss. |
| 5 | `race_lost` | A competitor with a higher priority fee lands first. Our transaction reverts on-chain with one of the expected reasons, the loss is exactly its gas (under $0.10), and it is recorded as `reverted`. |
| 6 | `price_shock_sequence` | Every profitable window the oracle finds (at least 10) is taken or rejected with a reason. Cumulative DB PnL == on-chain deltas. |
| 7 | `malicious_flashloan` | A foreign flash loan, a direct `execute` and a direct callback all revert. Executor balances are unchanged. |
| 8 | `spoofed_symbol` | A fake "USDC" at a huge fake gap is never treated as USDC. Nothing executes. |
| 9 | `api_and_dashboard` (`tests/e2e/test_dashboard.py`) | Starts the API and a WebSocket client first, then runs scenario 1. The connected client receives the trade as it happens. REST and WS values equal the DB and the chain. Playwright, against the built dashboard, sees the execution row, the route, the PnL and the realised profit. |

**Tolerance.** Realised must equal predicted *exactly* when no earlier transaction in the same block touched the route's pools. V2 math is replicated in integers, V3 uses the protocol's QuoterV2, and the premium uses the deployed pool's rounding. When an earlier same-block transaction moved the pools, the bot could not have seen that state, so the test asserts realised ≥ `minProfit` instead (DECISIONS D19).

**Output of `arbbot scenario all`** (deterministic: fixed timeline and base fee; tx hashes shortened):

```
[profitable_v2_v2]
  SUCCESS  detected@block 31  route: WETH->USDC on SushiV2 0.30% | USDC->WETH on UniV2B 0.30%
           size 3.416019 WETH | predicted 0.023480 | simulated 0.023480 | realized 0.023480 WETH | gas 359344 | net $70.33 | tx 0xe47f9be0f5…
[profitable_v3_v2]
  SUCCESS  detected@block 38  route: WETH->USDC on UniswapV3 0.30% | USDC->WETH on UniV2B 0.30%
           size 6.028945 WETH | predicted 0.041442 | simulated 0.041442 | realized 0.041442 WETH | gas 350092 | net $124.22 | tx 0xb10f676f88…
[gap_below_costs]
  opportunities: 2  rejected by reason: {'below_min_profit': 2}   bot txs: 0
[thin_liquidity]
  SUCCESS  detected@block 43  route: DAI->WETH on UniV2B 0.30% | WETH->DAI on SushiV2 0.30%
           size 346.319771 DAI | predicted 26.546190 | simulated 26.546190 | realized 26.546190 DAI | gas 360650 | net $26.44 | tx 0x7dedce99e7…
  opportunities: 6  rejected by reason: {'no_edge': 2, 'in_flight': 1, 'liquidity_too_low': 2}
[race_lost]
  REVERTED detected@block 37  route: USDC->WETH on SushiV2 0.30% | WETH->USDC on UniV2B 0.30%
           size 51939.191565 USDC | predicted 1899.906917 | simulated 1899.906917 | realized 0.000000 USDC | gas 123811 | net $-0.03 | tx 0x41749e40f9…
           error: reverted on-chain: Error('UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT')
[price_shock_sequence]  7 trades, all SUCCESS; 3 had an earlier same-block tx move the pools (realised > predicted), e.g.
  SUCCESS  detected@block 70  route: WETH->USDC on UniswapV3 0.05% | USDC->WETH on SushiV2 0.30%
           size 24.843002 WETH | predicted 0.693349 | simulated 0.693349 | realized 0.693349 WETH | gas 322836 | net $2079.95 | tx 0xb40ff9a3a8…
  opportunities: 38  rejected by reason: {'no_edge': 14, 'in_flight': 17}
[malicious_flashloan]
  attack foreign_flashloan: REVERTED (UnauthorizedInitiator(0x057ef64e…))
  attack direct_execute: REVERTED (OwnableUnauthorizedAccount(0x90f79bf6…))
  attack direct_callback: REVERTED (UnauthorizedLender(0x90f79bf6…))
[spoofed_symbol]
  opportunities: 0   bot txs: 0
```

How to read this output:
- **Hermetic dollar amounts are not market evidence.** The scenarios create artificial gaps on purpose.
- **`in_flight`** marks the opposite-direction route on the same pools in the same block. Only the better one is sent.

### Mutation check (`make mutation-check`, `scripts/mutation_check.py`)

The script first runs every test it will use, unmutated, and requires them all to pass. It then applies one mutation at a time and runs the tests that guard that line. The mutation counts as killed only if a **named test fails**; a crash does not count. Afterwards it restores the sources byte for byte and rebuilds the contracts after Solidity mutations.

- Run a subset with `scripts/mutation_check.py <name> …`.
- List the mutations with `--list`.

| Mutation | Change | Killed by (tests that fail with the mutation applied) |
|---|---|---|
| `cost_sign_flip` | Net profit adds gas instead of subtracting it | `test_strategy.py::test_net_profit_subtracts_costs`, `test_scenarios.py::test_expectations[gap_below_costs]` |
| `cost_drop_l1_fee` | Gas cost drops the OP-stack L1 data fee | `test_strategy.py::test_gas_cost_includes_l2_and_l1` |
| `initiator_check` | Callback no longer checks `initiator == address(this)` | forge `test_attack_foreignFlashLoanNamingExecutorIsRejected` |
| `lender_check` | Callback no longer checks `msg.sender == AAVE_POOL` | forge `test_attack_directCallbackIsRejected`, `test_attack_directCallbackCannotSpendIdleFunds` |
| `min_profit` | `minProfit` not enforced | forge `test_revertsWhenProfitBelowMinProfit`, `test_probe_minProfitIsRecheckedAfterTheLoan`, `test_fixed_hugeMinProfitIsInsufficientProfitNotAPanic` |
| `trade_auth` | Anyone may call `execute()` | forge `test_onlyOwnerCanExecute`, `test_fixed_hotOperatorTradesForAColdOwner`, `test_probe_ownershipHandoverIsTwoStep` |
| `step_floor` | The executor's own `minAmountOut` check is gone | forge `test_probe_lyingRouterHitsStepOutputTooLow` |
| `partial_fill` | A partly filled middle step is accepted | forge `test_fixed_partialFillOfAMiddleStepReverts`, `test_fixed_senderPaysFeeTokenCannotEatIdleBalance` |
| `token_by_symbol` | Token identity falls back to `symbol()` | `test_safety.py::test_identify_uses_address_not_symbol`, `test_scenarios.py::test_expectations[spoofed_symbol]` |
| `sender_chain_guard` | Chain-id guard bypassed | `test_safety.py::test_guard_refuses_real_chain_ids[scenario/fork/live]`, `test_local_chain.py::test_sender_signs_local_chain_only_and_rechecks_every_send` |
| `premium_rounding` | Premium rounded half-up instead of up | `test_math.py::test_flash_premium_matches_deployed_aave` (3 vectors, including 84,542,127 → 42,272 from the fork) |
| `live_caps_unwired` | Per-trade cap and kill switch never consulted | `test_safety.py::test_sender_applies_live_caps_to_anything_that_is_not_local_anvil` |
| `gas_underreported` | Gas booked at a tenth of what was paid | `test_scenarios.py::test_invariants[*]` |
| `half_the_routes` | Only one borrow direction is searched | `test_scenarios.py::test_every_profitable_window_…[*]` |
| `engine_blind_at_first` | The first blocks after start are not evaluated | `test_scenarios.py::test_every_profitable_window_…[*]` |
| `lost_on_rpc_error` | An RPC error during evaluation drops the opportunity | `test_operations.py::test_rpc_error_during_evaluation_does_not_lose_the_opportunity` |
| `late_logs_ignored` | Events a lagging node left out are never looked at | `test_operations.py::test_a_log_the_fleet_served_late_is_still_seen` |
| `lost_send_response` | A send without an answer is treated as not sent | `test_operations.py::test_tx_is_recorded_when_the_send_response_is_lost[every]` |
| `dust_price` | Any direct pool sets the price, however small | `test_operations.py::test_a_dust_pool_does_not_set_the_usd_price` |

The script prints the "killed by" list itself.

## 2. `make e2e-fork`

1. `arbbot rpc-probe --print-url` checks each candidate endpoint for chain id `0x2105`, archive state at the pinned block, and a short burst without 429. It picks the first healthy one. If every candidate fails, the target prints the probe output and **fails**.
2. `pytest tests/fork` starts `anvil --fork-url <probe> --fork-block-number 73190000 --chain-id 31337`. Foundry's RPC cache is left on, so repeat runs barely touch the endpoint.
   - `test_doctor_passes_on_fork`: every address in `registry/base.json` has code and the right identity (factory↔router wiring, `WETH()`, token `symbol()`/`decimals()`, Aave reserves and `FLASHLOAN_PREMIUM_TOTAL`).
   - `test_quote_accuracy_against_onchain_and_real_swaps`: every liquid WETH/USDC, WETH/cbBTC and WETH/cbETH pool the engine discovers on Uniswap V3 (every enabled fee tier), Aerodrome (volatile and stable), Uniswap V2 and SushiV2, selling WETH. For 0.01, 1 and 0.123… WETH, the adapter quote must equal both the protocol's own quote (QuoterV2, `getAmountsOut`, `pool.getAmountOut`) and the output of a real swap through the real router (snapshot/revert), exactly.
   - `test_induced_arbitrage_with_real_aave_and_routers`: a whale dumps WETH on one venue, the engine finds the gap, deploys `ArbExecutor` against the **real** Aave pool, and executes through the real routers. Realised == simulated == predicted, net > 0.
   - `test_takes_a_real_gap_on_untouched_historical_state`: Base exactly as it was at the end of block 73,061,495, where the backtest found a gap still open. No whale, no setup. The bot must find the gap, borrow from the real Aave pool and realise exactly its prediction (docs/BACKTEST.md).
   - `test_sender_never_signs_for_real_base`
3. `FOUNDRY_PROFILE=fork forge test` in `contracts/` (`contracts/test/fork/BaseFork.t.sol`):
   - The legacy 8-field `ExactInputSingleParams` reverts on SwapRouter02 (the old contract's bug, reproduced).
   - The Aave premium rounds up.
   - A foreign flash loan through the real pool is rejected.
   - An induced arbitrage via the real pool is profitable.
   - No gap means a revert.

## 3. `make paper`

`pytest tests/paper` follows live Base read-only for `PAPER_S` seconds (default 150), through the healthy endpoints from the probe with failover. If no endpoint is healthy it fails; it is never skipped. It asserts:
- At least 10 head updates.
- Chain time covered ≥ 0.7 × the run duration, measured from block timestamps.
- A final lag ≤ 15 s behind the chain head.
- At least 50 pools tracked.
- Zero executions, and only `rejected` or `would_execute` statuses.
- The sender refuses chain 8453 in paper mode.

**Expected result: nothing profitable.** No threshold is tuned to manufacture opportunities.

The target wraps the run in `caffeinate -is` on macOS. Idle sleep suspends the process, and a suspended run misses minutes of blocks and fails the liveness assertions. `make e2e-fork` is wrapped the same way.

## 4. Backtest against real arbitrage

`docs/BACKTEST.md` replays a day of real Base arbitrage on exact historical state. It shows the engine detects and executes correctly, and also that it would keep about $0.56 a day.

## Results

The latest run of each tier is recorded in `docs/OVERHAUL_PROGRESS.md`.
