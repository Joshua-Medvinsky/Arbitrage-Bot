"""Uniswap V2 and forks (SushiSwap V2, ...): constant product, fee on input."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from web3 import Web3

from arbbot import abis
from arbbot.chain import Call, checksum
from arbbot.dexes.base import ZERO_ADDRESS, DexAdapter, DexKind, Pool, StepTuple

SYNC_V2 = "0x" + Web3.keccak(text="Sync(uint112,uint112)").hex().removeprefix("0x")
PAIR_CREATED = "0x" + Web3.keccak(text="PairCreated(address,address,address,uint256)").hex().removeprefix(
    "0x"
)


def v2_amount_out(amount_in: int, reserve_in: int, reserve_out: int, fee_bps: int) -> int:
    """UniswapV2Library.getAmountOut generalised to any fee in basis points (30 bps == 997/1000)."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    with_fee = amount_in * (10_000 - fee_bps)
    return (with_fee * reserve_out) // (reserve_in * 10_000 + with_fee)


class UniswapV2Adapter(DexAdapter):
    kind = "uniswap_v2"
    dex_kind = DexKind.UNI_V2_LIKE
    step_gas = 95_000

    @property
    def fee_bps(self) -> int:
        return self.cfg.fee_bps if self.cfg.fee_bps is not None else 30

    def discovery_calls(self, token_a: str, token_b: str) -> list[tuple[Call, dict[str, Any]]]:
        return [
            (self.chain.make_call(self.cfg.factory, abis.UNI_V2_FACTORY, "getPair", token_a, token_b), {})
        ]

    def make_pool(self, address: str, token0: str, token1: str, meta: dict[str, Any]) -> Pool:
        return Pool(self.name, self.kind, checksum(address), checksum(token0), checksum(token1), self.fee_bps)

    def creation_event_topic(self) -> str | None:
        return PAIR_CREATED

    def decode_creation_log(self, log: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]] | None:
        t0 = checksum("0x" + log["topics"][1].hex()[-40:])
        t1 = checksum("0x" + log["topics"][2].hex()[-40:])
        data = bytes(log["data"])
        pair = checksum("0x" + data[12:32].hex())
        return pair, t0, t1, {}

    def state_calls(self, pool: Pool) -> list[Call]:
        return [self.chain.make_call(pool.address, abis.UNI_V2_PAIR, "getReserves")]

    def apply_state(self, pool: Pool, results: Sequence[tuple[bool, Any]], block: int) -> None:
        ok, value = results[0]
        if ok:
            pool.reserve0, pool.reserve1 = int(value[0]), int(value[1])
            pool.state_block = block

    def change_topics(self) -> list[str]:
        return [SYNC_V2]

    def marginal_rate(self, pool: Pool, token_in: str) -> float:
        r_in, r_out = (
            (pool.reserve0, pool.reserve1) if pool.is_token0(token_in) else (pool.reserve1, pool.reserve0)
        )
        if r_in == 0:
            return 0.0
        return (r_out / r_in) * (1 - pool.fee / 10_000)

    def quote_local(self, pool: Pool, token_in: str, amount_in: int) -> int | None:
        r_in, r_out = (
            (pool.reserve0, pool.reserve1) if pool.is_token0(token_in) else (pool.reserve1, pool.reserve0)
        )
        return v2_amount_out(amount_in, r_in, r_out, pool.fee)

    def has_liquidity(self, pool: Pool) -> bool:
        return pool.reserve0 > 0 and pool.reserve1 > 0

    def step(self, pool: Pool, token_in: str, min_out: int) -> StepTuple:
        return (
            int(self.dex_kind),
            self.cfg.router,
            checksum(token_in),
            checksum(pool.other(token_in)),
            0,
            False,
            ZERO_ADDRESS,
            int(min_out),
        )
