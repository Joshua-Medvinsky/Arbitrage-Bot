"""Turn a sized cycle into ArbExecutor calldata."""

from __future__ import annotations

from dataclasses import dataclass

from web3.contract import Contract

from arbbot.dexes import DexAdapter, StepTuple
from arbbot.strategy.cycles import Cycle
from arbbot.strategy.sizing import SizedTrade


@dataclass(frozen=True)
class BuiltTx:
    asset: str
    amount: int
    steps: list[StepTuple]
    min_profit: int
    calldata: bytes


def apply_slippage(amount: int, bps: int) -> int:
    return amount * (10_000 - bps) // 10_000


def build_steps(
    cycle: Cycle, adapters: dict[str, DexAdapter], trade: SizedTrade, slippage_bps: int
) -> list[StepTuple]:
    return [
        adapters[cycle.buy.dex].step(
            cycle.buy, cycle.borrow.address, apply_slippage(trade.mid_out, slippage_bps)
        ),
        adapters[cycle.sell.dex].step(
            cycle.sell, cycle.mid.address, apply_slippage(trade.final_out, slippage_bps)
        ),
    ]


def build_execute(
    executor: Contract,
    cycle: Cycle,
    adapters: dict[str, DexAdapter],
    trade: SizedTrade,
    min_profit: int,
    slippage_bps: int,
) -> BuiltTx:
    steps = build_steps(cycle, adapters, trade, slippage_bps)
    data = executor.encode_abi(
        "execute", args=[cycle.borrow.address, trade.amount, steps, max(0, min_profit)]
    )
    return BuiltTx(cycle.borrow.address, trade.amount, steps, max(0, min_profit), bytes.fromhex(data[2:]))
