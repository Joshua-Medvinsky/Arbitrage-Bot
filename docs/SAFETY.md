# Safety model

This repository is a **simulation-verified** arbitrage bot. Everything it executes runs on a local anvil chain: a hermetic one, or a fork of Base that we start ourselves. Against real Base it only reads.

It has never traded real funds, and nothing here shows it would be profitable if it did. See "What going live would take" at the end.

## 1. Who may sign

`bot/arbbot/execution/sender.py` is the **only** code that signs transactions. `allowed_signing_chain_id()` decides, and `Sender` re-runs that check before **every** send, because the endpoint could change under a running bot.

| Configuration | Result |
|---|---|
| `mode=paper` (the default) | Refuses. Paper mode builds no `Sender` at all, so the engine has no signer. |
| RPC chain id ≠ 31337, no live opt-in | Refuses. Base (8453), Base Sepolia (84532), Ethereum (1) and Arbitrum (42161) are all refused. |
| Chain id 31337 but **any** configured endpoint is not loopback | Refuses. A remote node claiming 31337 is not "our anvil". |
| Chain id 31337, every endpoint loopback | Signs, with the **constant** chain id 31337. |
| Live: `ARBBOT_MODE=live` **and** `ARBBOT_LIVE=I_ACCEPT_REAL_FUNDS_RISK` **and** the RPC reports 8453 | Signs for 8453, subject to the per-trade cap (`ARBBOT_MAX_BORROW_USD`) and the kill switch (stops once cumulative realised PnL ≤ −`ARBBOT_MAX_LOSS_USD`). |

Why the local-chain rule holds even against a lying RPC:
- Every chain we start, the Base fork included, runs with `--chain-id 31337` (DECISIONS D8).
- A transaction signed for 31337 is invalid on any real network: EIP-155 replay protection.
- The sender never takes the chain id to sign with from the RPC.

The live path is **off by default, has never been enabled, and is not tested positively in this repository.** The tests prove only that it stays closed.

### Tests that prove it

- `tests/unit/test_safety.py`
  - `test_guard_refuses_real_chain_ids`: 8453, 84532, 1, 42161 and 10 in modes `scenario` and `fork`, and in `live` without the opt-in phrase.
  - `test_guard_allows_only_loopback_31337_by_default`
  - `test_paper_mode_never_signs`
  - `test_live_requires_both_mode_and_exact_phrase`
  - `test_live_is_off_by_default`
- `tests/integration/test_local_chain.py::test_sender_signs_local_chain_only_and_rechecks_every_send`: signs on 31337, then refuses after `anvil_setChainId 8453` on the same node.
- `tests/integration/test_local_chain.py::test_paper_mode_engine_has_no_signer_even_on_a_local_chain`
- `tests/fork/test_fork.py::test_sender_never_signs_for_real_base`: refuses every non-live configuration against a real Base endpoint.
- `tests/paper/test_paper.py`
  - `test_paper_mode_follows_live_base_and_never_signs`: follows live Base for 150 s and records no executions.
  - `test_sender_refuses_live_base_in_paper_mode`
- `make mutation-check`, mutation `sender_chain_guard`: bypassing the chain-id check makes the tests above fail.

## 2. Keys

- Tests and scenarios use **only anvil's public dev keys** (`sim/anvil.py::DEV_KEYS`).
- `ARBBOT_PRIVATE_KEY` is a pydantic `SecretStr`: it prints as `**********`. It is unwrapped in one place, where `arbbot run` hands it to `Sender`. It is never logged and never stored in SQLite.
- `Settings.public_view()` is the only configuration the API exposes. It contains no key and no RPC URLs, because URLs can embed provider API keys.
- `.env` and `.env.*` are git-ignored. `.env.example` contains no values.

## 3. The contract (`contracts/src/ArbExecutor.sol`)

**Who can trigger it**
- `execute()`, `rescue()` and `rescueEth()` are `onlyOwner` (OpenZeppelin `Ownable2Step`).

**The flash-loan callback**
- `executeOperation` requires `msg.sender == AAVE_POOL` (`UnauthorizedLender`) **and** `initiator == address(this)` (`UnauthorizedInitiator`).
- Proven by forge attack tests, hermetic scenario 7 (`malicious_flashloan`), and `BaseFork.t.sol::test_realAave_foreignFlashLoanIsRejected` against the real Aave pool.
- `test_attack_directCallbackCannotSpendIdleFunds` shows a direct callback cannot route the executor's idle balance through an attacker's "router".

**Profit and slippage**
- Every leg enforces `minAmountOut` (`StepOutputTooLow`).
- The whole trade enforces `minProfit` on the balance after repayment (`InsufficientProfit`). A trade either clears the bar or reverts and costs only gas.
- Fuzz test `testFuzz_neverLosesFunds` (512 runs) checks this over random reserves and sizes.
- Idle balances are not counted as profit (`test_idleBalanceIsNotCountedAsProfit`).

**Approvals and custody**
- Each approval is `SafeERC20.forceApprove` for the exact amount, reset to 0 after the swap.
- A malicious router cannot over-pull or keep funds (`test_attack_greedyRouterCannotOverPullOrKeepFunds`).
- Profit goes to the owner at the end of every trade, so the contract holds nothing between trades.

**Code hygiene**
- No string dispatch and no test-only flags in production code.

**Mutations killed:** `initiator_check`, `lender_check`, `min_profit` and `premium_rounding`.

## 4. Token identity

Tokens are identified by **address**, against the registry allowlist (`bot/arbbot/tokens.py`). A token's self-reported `symbol()` is display-only.
- Scenario 8 (`spoofed_symbol`): a fake token whose symbol is `"USDC"` sits at a huge fake price gap. It is never treated as USDC and never traded.
- The `token_by_symbol` mutation is killed.

## 5. What the bot does not do

- **No sandwiching and no front-running.** Base has no public mempool. The bot evaluates only state already included in a block and never orders its transaction around someone else's pending one.
- **Nothing is broadcast to a real network.** The paper tier uses `eth_call`, `eth_getLogs` and other read-only RPCs.
- **No trading from the dashboard.** The API is read-only: GET endpoints plus a WebSocket, with SQLite opened `mode=ro`. Writes return 405 (`tests/integration/test_api.py::test_api_is_read_only`).

## 6. What going live would take

None of this has been done. In rough order:

1. **Review and audit** `ArbExecutor.sol` externally. The tests here are thorough but written by the same author as the code.
2. **Deploy** with a reviewed script to Base Sepolia first. Exercise the live path there with throwaway funds and small caps, then repeat the fork tests against the deployed address.
3. **Keys:** a dedicated hot wallet holding only gas money, with the key in a KMS/HSM or at least an OS keychain, never in `.env` on a shared machine. The executor's owner should be a separate cold address that can `rescue()`.
4. **Competitiveness:**
   - Paper mode found **0 profitable opportunities** in every run against live Base (see `docs/TESTING.md`). Simple two-pool gaps on Base's main pools appear to be closed within the same block by faster bots.
   - Competing would need lower latency: a paid or self-hosted node, Flashblocks preconfirmations, and private or priority submission. It would also need more venues (Aerodrome Slipstream, Uniswap V4) and multi-hop routes.
   - All of that is new engineering whose results this repo cannot predict.
5. **Operations:**
   - Monitoring and alerting on the kill switch.
   - Accounting for gas burned by reverted trades. The `race_lost` scenario shows this cost is real.
   - A runbook for pausing (ownership, `rescue()`).
6. Only then set `ARBBOT_MODE=live`, `ARBBOT_LIVE`, `ARBBOT_PRIVATE_KEY`, `ARBBOT_EXECUTOR_ADDRESS` and conservative `ARBBOT_MAX_BORROW_USD` / `ARBBOT_MAX_LOSS_USD`, and accept that real funds can be lost.
