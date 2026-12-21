"""Batched quoting and trade-size optimisation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from web3.exceptions import Web3RPCError
from web3.types import BlockIdentifier

from arbbot.chain import Call, Chain
from arbbot.dexes import DexAdapter, Pool
from arbbot.strategy.cycles import Cycle

#: Quotes per eth_call. A large QuoterV2 quote can cross hundreds of ticks (millions of gas), and public Base
#: RPCs cap eth_call at about 500M gas: 150 such quotes in one call exceeded it.
QUOTES_PER_CALL = 60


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
            results: list[tuple[bool, Any]] = []
            for k in range(0, len(calls), QUOTES_PER_CALL):
                results += self._quote_chunk(calls[k : k + QUOTES_PER_CALL], block)
            for i, (ok, value) in zip(pending, results, strict=True):
                out[i] = self.adapters[requests[i][0].dex].decode_quote(value) if ok else 0
        return out

    def _quote_chunk(self, calls: list[Call], block: BlockIdentifier) -> list[tuple[bool, Any]]:
        """One eth_call. If it is over the endpoint's eth_call gas cap, split it in half and try again."""
        self.onchain_calls += 1
        try:
            return self.chain.multicall(calls, block=block)
        except Web3RPCError as exc:
            if len(calls) == 1 or "gas" not in str(exc).lower():
                raise
        half = len(calls) // 2
        return self._quote_chunk(calls[:half], block) + self._quote_chunk(calls[half:], block)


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


def optimise_sizes(
    jobs: Sequence[tuple[Cycle, int, int]],
    quoter: Quoter,
    premium_bps: int,
    rounds: int = 8,
    points: int = 12,
    block: BlockIdentifier = "latest",
    rel_tolerance: float = 1e-6,
) -> list[SizedTrade]:
    """The borrow size with the highest gross profit for every ``(cycle, min_amount, max_amount)`` job.

    Profit is concave in size. Round 1 samples a geometric grid over [min, max]; each later round samples a
    linear grid inside the bracket around the best point, until the bracket is narrower than
    ``rel_tolerance`` of the size (or ``rounds`` is reached).

    All jobs advance in lock-step and share one batched quote per leg and round. A price move makes dozens of
    cycles worth sizing at once. Sizing them one after another cost 2 x rounds RPC round trips each: 2-28 s
    per block on Base, measured against historical blocks, while such gaps last 1-9 blocks (0.2-1.8 s).
    """
    grids = [_geometric(max(1, lo), max(lo, hi), points) for _, lo, hi in jobs]
    best: list[SizedTrade | None] = [None] * len(jobs)
    active = list(range(len(jobs)))
    for _ in range(rounds):
        if not active:
            break
        legs1 = quoter.quote_many(
            [(jobs[j][0].buy, jobs[j][0].borrow.address, x) for j in active for x in grids[j]], block
        )
        mids = iter(legs1)
        legs2 = quoter.quote_many(
            [(jobs[j][0].sell, jobs[j][0].mid.address, next(mids)) for j in active for _ in grids[j]], block
        )
        pos, still = 0, []
        for j in active:
            grid = grids[j]
            trades = [
                SizedTrade(x, legs1[pos + k], legs2[pos + k], flash_premium(x, premium_bps))
                for k, x in enumerate(grid)
            ]
            pos += len(grid)
            idx = max(range(len(trades)), key=lambda k: trades[k].gross_profit)
            top = best[j]
            if top is None or trades[idx].gross_profit > top.gross_profit:
                top = best[j] = trades[idx]
            lo = grid[idx - 1] if idx > 0 else grid[0]
            hi = grid[idx + 1] if idx + 1 < len(grid) else grid[-1]
            if hi - lo > max(1, int(top.amount * rel_tolerance)):
                grids[j] = _linear(lo, hi, points)
                still.append(j)
        active = still
    out = [t for t in best if t is not None]
    assert len(out) == len(jobs)
    return out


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
    """:func:`optimise_sizes` for a single cycle."""
    return optimise_sizes(
        [(cycle, min_amount, max_amount)], quoter, premium_bps, rounds, points, block, rel_tolerance
    )[0]
