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
- **Choice:** `contracts/src/sim/SimFlashLender.sol` reproduces the receiver-visible semantics exactly (premium = `percentMul` half-up rounding, funds sent before callback, `initiator = msg.sender`, pull of amount+premium after). The **real** Aave pool is exercised in fork mode.
