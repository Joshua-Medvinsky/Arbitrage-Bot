"""Two-leg arbitrage cycles: borrow X, swap X->Y on pool A, swap Y->X on pool B, repay X."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from arbbot.dexes import DexAdapter, Pool
from arbbot.tokens import Token, TokenRegistry


@dataclass(frozen=True)
class Cycle:
    borrow: Token
    mid: Token
    buy: Pool  # leg 1: borrow -> mid
    sell: Pool  # leg 2: mid -> borrow

    @property
    def id(self) -> str:
        return f"{self.borrow.symbol}:{self.buy.key}>{self.sell.key}"

    @property
    def label(self) -> str:
        return f"{self.borrow.symbol}->{self.mid.symbol} on {self.buy.label} | {self.mid.symbol}->{self.borrow.symbol} on {self.sell.label}"

    @property
    def pair_label(self) -> str:
        return f"{self.borrow.symbol}/{self.mid.symbol}"


def group_by_pair(pools: Iterable[Pool]) -> dict[tuple[str, str], list[Pool]]:
    groups: dict[tuple[str, str], list[Pool]] = {}
    for p in pools:
        groups.setdefault(p.pair_key, []).append(p)
    return groups


def enumerate_cycles(
    pools_by_pair: dict[tuple[str, str], list[Pool]],
    tokens: TokenRegistry,
    only_pairs: set[tuple[str, str]] | None = None,
) -> Iterator[Cycle]:
    for pair, pools in pools_by_pair.items():
        if only_pairs is not None and pair not in only_pairs:
            continue
        if len(pools) < 2:
            continue
        a, b = tokens.resolve(pair[0]), tokens.resolve(pair[1])
        if a is None or b is None:  # never trade a token that is not allowlisted by address
            continue
        for borrow, mid in ((a, b), (b, a)):
            if not borrow.flash_loanable:
                continue
            for p1 in pools:
                for p2 in pools:
                    if p1.key != p2.key:
                        yield Cycle(borrow, mid, p1, p2)


def marginal_edge(cycle: Cycle, adapters: dict[str, DexAdapter], premium_bps: int) -> float:
    """Profit per unit borrowed for an infinitesimal trade (after fees and flash premium).

    Each leg's output is concave in its input, so the cycle's profit is concave in size; if this edge is
    <= 0, no size is profitable and the cycle can be skipped without quoting.
    """
    r1 = adapters[cycle.buy.dex].marginal_rate(cycle.buy, cycle.borrow.address)
    r2 = adapters[cycle.sell.dex].marginal_rate(cycle.sell, cycle.mid.address)
    return r1 * r2 / (1 + premium_bps / 10_000) - 1
