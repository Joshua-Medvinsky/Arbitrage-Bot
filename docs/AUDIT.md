# Audit of `main` (baseline before the overhaul)

Baseline: `origin/main` as cloned on 2026-12-20. "On-chain" evidence was read from Base mainnet (chain id 8453) through `https://mainnet.base.org` with read-only `eth_call` / `eth_getCode`. Fork evidence comes from an anvil fork of Base at block 73,190,000.

Verdicts: **Confirmed** (the claim is true), **Partly** (true with a correction), **Refuted** (the claim is false).

## 1. Data sources

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 1.1 | Every price source uses `api.thegraph.com/subgraphs/name/...`, which is dead. | `config.py` lines 14–16. `curl` on all three URLs (uniswap-v3, aerodrome-v2, balancer-v2) returns `301 Moved Permanently` from Cloudflare, with no data. | Confirmed | No subgraphs. Pools are discovered from factory contracts, and state is read on-chain in one Multicall3 batch per block. |
| 1.2 | The Uniswap V3 subgraph is the Ethereum mainnet one, not Base. | The URL is `uniswap/uniswap-v3`, the hosted-service name of the Ethereum mainnet subgraph. | Confirmed | As 1.1. |
| 1.3 | Pairs are keyed by symbol strings, so spoofed tokens collide. | `arbitrage_bot.py` builds `pair_key = f"{symbol}/{symbol}"` at lines 732, 805 and 988, then `prices[pair_key] = …`. Two pools with the same symbols overwrite each other (last writer wins). A token whose `symbol()` is `"USDC"` lands in the real USDC slot. | Confirmed | `tokens.py` keys tokens by **address** and identifies them against the registry allowlist. Scenario 8 (`spoofed_symbol`) proves a fake "USDC" is never treated as USDC. The `token_by_symbol` mutation is killed. |
| 1.4 | token0/token1 orientation is not normalised across DEXes. | Each DEX stores `token0Price` under its own `token0/token1` order (lines 725–740 and 800–810). Genuine Uniswap/Aerodrome pools sort tokens by address, so orientation happens to agree for real tokens. The comparison logic never checks it, though. | Partly | Adapters quote `amount_in` of an address-identified `token_in` → `token_out`. There is no "price" orientation left to confuse. |

## 2. Addresses

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 2.1 | Three different "SushiSwap factory" addresses. | `.env.example` line 27: `0x6B3595…`, which has **no code** on Base (`eth_getCode` = `0x`; it is the SUSHI token on Ethereum). `config.py` line 31: `0x80C7DD17…`, whose `name()` on Base is `"SushiSwap V3 Positions NFT-V1"` (a position manager, not a factory). `arbitrage_bot.py` line 1018: `0x71524B4f…`, which **is** the Sushi V2 factory on Base (`allPairsLength()` = 6,201). | Confirmed. One of the three is right. | A single verified registry, `bot/arbbot/registry/base.json`. `arbbot doctor` checks every address on-chain (code present, `factory()`/`WETH()` wiring, `symbol()`/`decimals()`, Aave pool and premium). It passes on the fork. |
| 2.2 | `config.SUSHI_FACTORY_ABI` is the NonfungiblePositionManager ABI. | `config.py` line 78: its constructor takes `_factory, _WETH9, _tokenDescriptor_`, which is the NPM constructor. | Confirmed | ABIs live in `bot/arbbot/abis.py`, one minimal ABI per protocol. |
| 2.3 | `UNISWAP_V3_ROUTER = 0x68b3…` is not Base's SwapRouter02. | On Base, `0x68b3…` has 2.1 kB of code and `factory()` does not decode to an address. Base SwapRouter02 `0x2626…` returns `factory()` = `0x33128a8f…` (the Uniswap V3 factory). | Confirmed | The registry uses `0x2626…`, which doctor verifies. |
| 2.4 | `FLASH_LOAN_RECEIVER_ADDRESS` differs between files, and `ZORA_ADDRESS` = WETH. | `config.py` line 155: `0x51795d44…`. `arbitrage_bot.py` line 101: `0x95DD361C…`. `config.py` line 36: `ZORA_ADDRESS` = `0x4200…0006` (WETH). | Confirmed | The executor address is a deployment output, passed with `--executor` or `ARBBOT_EXECUTOR_ADDRESS`, or taken from the sim deploy. Zora was dropped. |
| 2.5 | (extra) Some token addresses are wrong. | The old weETH address `0xd9aa30E1…` has no code on Base. | Confirmed | Registry weETH is `0x04C0599A…`, verified by doctor (`symbol()` = `weETH`, Aave reserve). |

## 3. Contract (`contracts/src/FlashLoanReceiver.sol`)

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 3.1 | It uses the old `ISwapRouter.ExactInputSingleParams` (with `deadline`) against SwapRouter02, so every Uniswap leg reverts. | Line 168: `deadline: block.timestamp + 300`. Fork test `test_legacySwapRouterStructRevertsOnSwapRouter02` (`contracts/test/fork/BaseFork.t.sol`): the 8-field struct reverts with empty data, and the 7-field `IV3SwapRouter` struct swaps successfully. | Confirmed | `ArbExecutor` uses the 7-field `IV3SwapRouter.ExactInputSingleParams`. Covered by the hermetic V3 scenarios and the fork induced-arb test. |
| 3.2 | The premium is hardcoded at 0.09%, while Aave on Base charges 5 bps. | `config.py` line 68: `FLASH_LOAN_FEE_PCT = 0.0009`. On-chain, `FLASHLOAN_PREMIUM_TOTAL()` = **5** (pool `0xA238Dd80…`, `POOL_REVISION` = 12). | Confirmed | The bot reads `FLASHLOAN_PREMIUM_TOTAL()` from the lender at bootstrap. **Extra finding:** the deployed pool rounds the premium **up**, not half-up (see 7.1). |
| 3.3 | `SUSHI_ROUTER` is the SUSHI token on Ethereum. | Line 22: `SUSHI_ROUTER = 0x6B3595…`, which has no code on Base. | Confirmed | Typed `Step` structs carry the router per leg. There are no hardcoded routers in the contract. |
| 3.4 | `executeOperation` does not check `initiator == address(this)`. | Line 67: only `require(msg.sender == address(pool))`. | Confirmed | `ArbExecutor` checks both. Forge attack tests, scenario 7 (`malicious_flashloan`) and the fork test `test_realAave_foreignFlashLoanIsRejected` (`UnauthorizedInitiator`) prove it against the real Aave pool. The `initiator_check` and `lender_check` mutations are killed. |
| 3.5 | `amountOutMinimum: 0`, no min-profit check, raw `approve`, string DEX dispatch, a `disableDexCalls` test flag, and no Aerodrome. | Line 170: `amountOutMinimum: 0`. Lines 160 and 189: `approve`. String dispatch via `keccak256(abi.encodePacked(buyDex)) == keccak256("Uniswap")`. Lines 25 and 122: `disableDexCalls`. There is no Aerodrome code path. | Confirmed | Per-step `minAmountOut` plus `minProfit` (`InsufficientProfit(actual, min)`), `SafeERC20.forceApprove` reset to 0 after each swap, an `enum DexKind`, no test flags, and an `AerodromeV2` step. The `min_profit` mutation is killed. |
| 3.6 | (extra) The old Foundry tests did not compile. | `forge test` on main: 4 × `Error (6160): Wrong argument count … 8 arguments given but expected 10` in `test/Integration.t.sol` (lines 173, 207, 227 and 248). | Confirmed | Replaced by `contracts/test/ArbExecutor.t.sol` (16 tests including fuzz and attacks), `RedTeam.t.sol` (27) and `BaseFork.t.sol` (5 fork tests). |
| 3.7 | (extra) The `aave-v3-core` submodule is archived. | GitHub API: `archived: true`. | Confirmed | Submodule removed. The two needed interfaces are vendored in `contracts/src/interfaces/IAaveV3Pool.sol` (DECISIONS D3). |

## 4. Strategy math

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 4.1 | `estimate_profit()` is negative by construction. | Lines 1279–1304. At baseline, `estimate_profit(1.0, 1.02)` returned **−1.96** for a 2% gap. | Confirmed | Profit is computed from real quotes for a real input size, in the borrowed token's base units: `out − amount − premium − gas`. Unit tests compare it with a brute-force search and pin exact V2/V3 vectors. |
| 4.2 | `validate_opportunity()` never checks net profit and auto-approves anything above 20%. | Line 189: `# Allow any opportunity with profit_pct > 20%`. | Confirmed | Every opportunity is stored with a machine-readable outcome. Execution requires simulated net profit ≥ `min_profit_usd` after all costs. Scenario 3 (`gap_below_costs`) records `below_min_profit` and sends no transaction. |
| 4.3 | ETH is hardcoded at $2,500; only spot mid-prices are used; fees, depth and impact are ignored; gas ignores the L1 fee; no sizing. | Line 1111: `weth_price_usd = 2500`. Prices are subgraph `token0Price` values. No reference to the GasPriceOracle (`0x420…0F`) or any L1 fee. There is no size search. | Confirmed | USD comes from an on-chain WETH/USDC pool and is used only for display and for USD-denominated limits. Gas cost = `gas × (baseFee + priority) + getL1Fee(calldata)` from the OP-stack oracle. The `cost_drop_l1_fee` mutation is killed. The size optimiser's profit is within 0.01% of a brute-force search. |
| 4.4 | Live execution is not implemented, yet the README says it runs live. | Lines 224 and 236: `"Live execution not implemented yet"`. Old README line 26: "**Live Trading Mode**: Execute real transactions on Base network". | Confirmed | The new README makes no live or profitability claims. A live path exists in code but is off by default and untested by design (`docs/SAFETY.md`). |

## 5. Backrun script (`scripts/monitoring/backrun_script.py`)

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 5.1 | It targets Arbitrum but uses Flashbots MEV-Share (Ethereum only) and Ethereum factory addresses. | It connects to the MEV-Share SSE stream and an Arbitrum RPC, and uses Ethereum UniV2/Sushi factories. | Confirmed | Deleted. Replaced by event-driven re-quoting: each block, `get_logs` on the tracked pools, then re-evaluate only the touched pools (DECISIONS D13). |
| 5.2 | It calls a missing `makeFlashLoan`, uses removed web3/eth-abi APIs, and crashes on import without `PRIVATE_KEY`. | `from eth_abi.codec import encode_abi` raises ImportError at baseline. `rawTransaction` is used. `Account.from_key(PRIVATE_KEY)` runs at import (line 22). `makeFlashLoan` exists nowhere in the repo. | Confirmed | Deleted. The new code never touches a key at import. Only `arbbot run` reads one, and hands it to `Sender`, which refuses before using it unless signing is allowed. |
| 5.3 | Base and Arbitrum have no public mempool to backrun. | Both use a centralised sequencer with a private mempool. | Confirmed (design fact) | Backrunning is not attempted. The bot reacts to included blocks. |

## 6. Stack and repo hygiene

| # | Claim | Evidence | Verdict | Fix |
|---|---|---|---|---|
| 6.1 | The stack is outdated. | `web3==6.11.3`, pytest 7.4.3 and other 2023 pins. Frontend: Tauri 1.5, Capacitor 5.5, ESLint 8, Vite 5. | Confirmed | web3 8.0.0, Python 3.12 via uv, React 19.3, Vite 8.4, TypeScript 7.1, Oxlint 1.98, Playwright 1.66, Tauri 2.13, Foundry 1.5.1, Solidity 0.8.28, OZ 5.7.0. |
| 6.2 | Two near-duplicate servers whose `execute_trade` echoes a fake profit. | `socketio_server.py` lines 232–244 return the client-supplied `profitUsd` as the profit. `flask_socketio_server.py` does the same. | Confirmed | Both deleted. `bot/arbbot/api.py` is read-only FastAPI + WebSocket over the SQLite store and has no trade endpoint. Tests assert writes return 405 and the DB is opened `mode=ro`. |
| 6.3 | Tauri spawns `arbitrage-bot-server.exe` and reads stats from a JSON file. | Tauri v1 `main.rs` line 92 spawns the exe. Lines 310–322 read the monitoring stats JSON. | Confirmed | Tauri v2 runs `arbbot api` as a sidecar. The UI reads only REST/WS (`docs/ARCHITECTURE.md`). |
| 6.4 | Windows binaries and an installer are committed. | `arbitrage-bot-server.exe` (25.1 MB), `demo-distribution/arbitrage-bot-server.exe` (14.5 MB), and an NSIS setup `.exe` (16.4 MB). | Confirmed | `git rm`'d. `*.exe`, `*.msi`, `*.dmg` and `*.app` are ignored. History is not rewritten. |
| 6.5 | More than 10 overlapping docs, ad-hoc `scripts/testing`, and `config.py` creating `logs/` at import. | 13 `.md` files. `scripts/testing/*.py` are five ad-hoc scripts against a configured RPC, not tests (no assertions; two of them sign and broadcast transactions). `config.py` line 141: `os.makedirs(…"logs")` at import. | Confirmed | Docs reduced to README + `docs/`. Tests live in `tests/` (pytest) and `contracts/test/` (forge). `arbbot.config` has no import side effects. |
| 6.6 | `aave-v3-core` may be archived. | See 3.7. | Confirmed | See 3.7. |
| 6.7 | (extra) The old web build worked. | `npm run build` on main: `vite … built in 1.16s`, exit 0. | Refuted as a breakage. It built, but rendered fake data from the servers in 6.2. | Rewritten anyway (DECISIONS D17). |

## 7. Facts learned during the overhaul (not in the pre-audit)

| # | Finding | Evidence | Consequence |
|---|---|---|---|
| 7.1 | Aave V3 on Base rounds the flash-loan premium **up**, not half-up (`percentMul`). | A Python fork test first predicted 44,873 and realised 44,872 base units. Forge fork test `test_aavePremiumRoundsUp` pins it: for example, amount 84,542,127 → premium 42,272. | `flash_premium()` and `SimFlashLender` use ceil. Mutation `premium_rounding` is killed. Realised profit now equals prediction exactly. |
| 7.2 | Base produces a block every **200 ms**. | 1,000 blocks in 200 s on mainnet. | Each poll processes every block since the last one (`get_logs` over the range), not one block per poll (DECISIONS D16). |
| 7.3 | Free public RPCs lag each other by tens of blocks and rate-limit bursts. | Paper runs saw `block not found` and HTTP 429 from lagging or busy endpoints. | `FailoverHTTPProvider` prefers the freshest healthy endpoint with cooldowns (DECISIONS D15). |
| 7.4 | web3.py's default middleware made 2 `eth_chainId` calls per `eth_call`. | Counted by `who_chainid` instrumentation: 45 `eth_chainId` per block before, 1 after. | The `validation`, `ens_name_to_address` and `gas_price_strategy` middlewares are removed (DECISIONS D15). |
