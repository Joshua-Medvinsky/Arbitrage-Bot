"""Batched quoting and trade-size optimisation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from web3.types import BlockIdentifier

from arbbot.chain import Chain
from arbbot.dexes import DexAdapter, Pool
from arbbot.strategy.cycles import Cycle


def flash_premium(amount: int, premium_bps: int) -> int:
    """Flash-loan premium as the deployed Aave V3 pool on Base charges it: ``ceil(amount * bps / 1e4)``.

    Early Aave V3 releases used half-up ``percentMul``; the Base pool (POOL_REVISION 12) rounds up, which
    contracts/test/fork/BaseFork.t.sol::test_aavePremiumRoundsUp pins against the real contract.
    """
    return -(-(amount * premium_bps) // 10_000)


class Quoter:
    """Answers many (pool, tokenIn, amountIn) quotes at once: local math where exact, one multicall otherwise."""

    def __init__(self, chain: Chain, adapters: dict[str, DexAdapter]) -> None:
        self.chain = chain
        self.adapters = adapters
        self.onchain_calls = 0

    def quote_many(
        self, requests: Sequence[tuple[Pool, str, int]], block: BlockIdentifier = "latest"
    ) -> list[int]:
        out: list[int] = [0] * len(requests)
        pending: list[int] = []
        for i, (pool, token_in, amount) in enumerate(requests):
            if amount <= 0:
                continue
            local = self.adapters[pool.dex].quote_local(pool, token_in, amount)
            if local is None:
                pending.append(i)
            else:
                out[i] = local
        if pending:
            calls = [self.adapters[requests[i][0].dex].quote_call(*requests[i]) for i in pending]
            self.onchain_calls += 1
            results = self.chain.multicall(calls, block=block)
            for i, (ok, value) in zip(pending, results, strict=True):
                out[i] = self.adapters[requests[i][0].dex].decode_quote(value) if ok else 0
        return out


@dataclass(frozen=True)
class SizedTrade:
    amount: int
    mid_out: int
    final_out: int
    premium: int

    @property
    def gross_profit(self) -> int:
        """Borrowed-token units left after repaying amount + premium (can be negative)."""
        return self.final_out - self.amount - self.premium


def _geometric(lo: int, hi: int, n: int) -> list[int]:
    if hi <= lo:
        return [lo]
    ratio = (hi / lo) ** (1 / (n - 1))
    pts = sorted({min(hi, max(1, int(lo * ratio**i))) for i in range(n)} | {hi})
    return pts


def _linear(lo: int, hi: int, n: int) -> list[int]:
    if hi <= lo + n:
        return list(range(max(1, lo), hi + 1)) or [lo]
    step = (hi - lo) / (n - 1)
    return sorted({min(hi, int(lo + step * i)) for i in range(n)} | {hi})


def optimise_size(
    cycle: Cycle,
    quoter: Quoter,
    min_amount: int,
    max_amount: int,
    premium_bps: int,
    rounds: int = 8,
    points: int = 12,
    block: BlockIdentifier = "latest",
    rel_tolerance: float = 1e-6,
) -> SizedTrade:
    """Find the borrow size with the highest gross profit (profit is concave in size).

    Round 1 samples a geometric grid over [min, max]; each later round samples a linear grid inside the
    bracket around the best point, until the bracket is narrower than ``rel_tolerance`` of the size (or
    ``rounds`` is reached). Each round is one batched quote per leg (no RPC at all for local-math pools).
    """
    grid = _geometric(max(1, min_amount), max(min_amount, max_amount), points)
    best: SizedTrade | None = None
    for _ in range(rounds):
        leg1 = quoter.quote_many([(cycle.buy, cycle.borrow.address, x) for x in grid], block)
        leg2 = quoter.quote_many([(cycle.sell, cycle.mid.address, y) for y in leg1], block)
        trades = [
            SizedTrade(x, m, f, flash_premium(x, premium_bps))
            for x, m, f in zip(grid, leg1, leg2, strict=True)
        ]
        idx = max(range(len(trades)), key=lambda i: trades[i].gross_profit)
        if best is None or trades[idx].gross_profit > best.gross_profit:
            best = trades[idx]
        lo = grid[idx - 1] if idx > 0 else grid[0]
        hi = grid[idx + 1] if idx + 1 < len(grid) else grid[-1]
        if hi - lo <= max(1, int(best.amount * rel_tolerance)):
            break
        grid = _linear(lo, hi, points)
    assert best is not None
    return best
