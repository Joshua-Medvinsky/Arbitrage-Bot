# Would it work in practice? A backtest against real Base arbitrage

The test suite proves the bot is **correct**. This document asks whether it would **work**: whether it would have caught the arbitrage that really happened on Base, and whether it would have kept any of the money.

Short answers:
- **Detection works.** On the exact on-chain state before each real arbitrage, the engine found every one worth more than $0.40 that falls within what it models. It sized each trade as well as or better than the bot that actually took it, and executing through the real Aave pool realised exactly the predicted profit.
- **It would not make money as designed.** Over 24 hours, the arbitrage on the pools it watches was worth about $289 gross. Almost all of it was same-block backrunning won in a priority-fee auction. Even with perfect latency, matching the winners' bids leaves this bot about **$0.56 per day**.

## Method

All reads came from free public Base RPCs. Every transaction went to a local anvil fork with chain id 31337, never to Base.

1. **Collect.** Swap events on Base for blocks 72,976,300–73,408,299 (24 hours, 2026-12-20/21), plus all venues for the last 2 hours. Six random chunks were fetched again from three different RPCs, and the results were identical.
2. **Classify.** Group events by transaction. A transaction counts as an arbitrage if it ends with no net outflow in any token and a gain in at least one. A random sample of 250 was re-checked from `Transfer` logs: 241 confirmed, 0 contradicted, and 9 inconclusive because native ETH was involved.
3. **Replay.** For each arbitrage on pools the engine tracks, fork Base at the block before it, replay the earlier transactions of that block, and check that the pools' logs match mainnet. anvil's `--fork-transaction-hash` silently replays nothing when combined with `--chain-id 31337`, so the replay was done by hand. Then run the real engine on that state, and on the end of the previous block as a block poller would see it. When it would trade, execute on the fork through the real Aave pool.
4. **Check two receipts by hand** (`cast receipt`). The day's largest arbitrage, `0x6c9728ec…`, used 274,477 gas at 271.9 gwei. The second largest, `0x8c5900b7…`, used 303,967 gas at 145.2 gwei.

The harness and raw data lived outside the repository. The part that can be reproduced from the repo is `tests/fork/test_fork.py::test_takes_a_real_gap_on_untouched_historical_state`. It forks block 73,061,495 exactly as Base left it, and requires the bot to find the gap, borrow from the real Aave pool and realise exactly the predicted profit.

## Results

### Detection and execution: correct

43 real arbitrages were replayed on proven-exact pre-trade state:

| Verdict | Count | Gross value |
|---|---|---|
| Detected (`would_execute`) | 20 | $300.30 |
| Correctly rejected: dust that could not pay the 5 bps premium plus gas | 20 | $0.28 |
| Missed: three-leg routes, which the engine does not model | 3 | $0.01 |

- **Executions:** 22 of 22 trades executed on the fork through the real Aave pool succeeded, with realised profit equal to the prediction to the base unit. They used 388k–522k gas.
- **Sizing:** the engine's size gave at least the real bot's profit in 40 of 40 cases (median ratio 1.001).
- **Paper mode:** at 12 historical block ends where a gap was still open, it reported `would_execute` 12 times out of 12.

### Where the money is: same-block backruns

- **Universe:** 321 arbitrages in 24 hours used only pools the engine tracks, worth $289 gross in total. The median was $0.003; four transactions held $280.
- **Timing:** in 78 of 258 two-leg cases, an earlier transaction **in the same block** opened the gap. Those 78 held $287.82 of the $288.96. A bot that reads the chain after each block sees them already closed (`no_edge`). That is what the engine saw at the end of the previous block for all four of the largest.
- **Gaps a block poller can see** (open at a block's end, profitable after costs): 86 in 24 hours, worth $2.15. After merging overlapping ones it is $1.16. Only $0.66 of them lasted 1 second, the engine's poll interval.
- **Paper runs:** at that rate, a 750-block run should see about 0.15 such gaps. Seeing none was the expected result.

### Why the bot keeps almost nothing: the auction

The winners paid a median 50% of gross profit as priority fees, $222 of $288 in total. The largest single bid was 272 gwei.

| Capital model, matching the winning bid, perfect latency | Profitable arbitrages per day | Kept per day |
|---|---|---|
| This bot: Aave flash loan (5 bps) and about 485k gas | 13 | $0.56 |
| A 0-bps flash lender, same 485k gas | 33 | $2.33 |
| Own capital and the winners' gas use (median 218k) | 246 | $91 |
| No competition at all | 38 | $257 |

**Why so little.** The premium and the gas both make it more expensive to win the auction. A flash loan plus two swaps through routers costs about twice the gas of the winners' contracts, which trade from their own balances. The $91/day row assumes winning the same-block backrun auction, which needs infrastructure this bot doesn't have.

### Coverage: most arbitrage on Base is outside the engine's universe

In 2 hours there were 8,405 arbitrages on all venues, worth $422 gross. Only 21 fell entirely within this engine's universe.
- **Venues:** in that window Aerodrome Slipstream traded about $25M on allowlisted pairs, more than every tracked pool combined ($9.1M). PancakeSwap V3 traded $3.6M and Uniswap V4 $0.34M.
- **Routes:** much of the rest used three or more legs, or tokens outside the allowlist.
- **What adapters alone would add:** two-leg arbitrages on allowlisted tokens, blocked only by venue, totalled $16.87 gross and $5.78 after the winners' fees. With this bot's capital model and gas, adapters for those venues would have added **$0.07** in those 2 hours.

## Problems the backtest found, now fixed

| Problem | Fix |
|---|---|
| **Too slow to act.** With a gap open, `evaluate()` took 7–28 s because every cycle's size search ran one after another. Gaps lasted 1–9 blocks (0.2–1.8 s). | All cycles are now sized in lock-step, sharing one batched quote per leg and round. Quote calls are split automatically when they exceed an endpoint's `eth_call` gas cap. On block 73,061,495 (whole market): 468 quote calls and 57 s, down to 110 calls and 20 s, with the same best trade. |
| A $10 minimum borrow hid real arbitrages sized at $4–9, and the rejection said "no size is profitable". | Minimum $1, and the reason now states the size range searched. |
| The L1 fee was read at "latest" instead of the evaluated block. | Read at the evaluated block. |
| Uniswap V3 fee tiers 200, 300 and 400 are enabled on Base but were not tracked. | Tracked. Fork quote accuracy now covers 11 WETH/USDC pools. |

## What it would take to compete

None of this is in the repository.

- **Speed.**
  - Compute Uniswap V3 quotes locally from tick data instead of through QuoterV2. That removes almost every per-block RPC call.
  - Follow Flashblocks or a private node rather than polling.
  - Even then, 20 s per busy block today means the bot only catches gaps that last several seconds.
- **The same-block auction.** Most of the value is in backrunning the transaction that opens a gap, in the same block. That takes per-transaction reaction to the sequencer's feed and a deliberate priority-fee strategy. The bot currently pays a fixed 0.001 gwei.
- **Cheaper execution.**
  - Trade from owned capital, or a 0-bps lender, instead of Aave's 5 bps.
  - Call pools directly rather than through routers. Together these could cut gas by about half.
- **Coverage.** Adapters for Slipstream, PancakeSwap V3 and Uniswap V4, and routes of three or more legs.

None of this changes the conclusion for the bot as specified. It is a correct, safe execution engine, and the market it would join is already taken by faster, cheaper competitors.
