"""Aerodrome V2 pools (Velodrome V2 design): volatile x*y=k and stable x^3*y + y^3*x curves.

Volatile pools are quoted locally with the pool's exact integer math; stable pools are quoted with the
pool's own ``getAmountOut`` via eth_call (their Newton-iteration math is easy to get subtly wrong).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from web3 import Web3

from arbbot import abis
from arbbot.chain import Call, checksum
from arbbot.dexes.base import DexAdapter, DexKind, Pool, StepTuple

SYNC_AERO = "0x" + Web3.keccak(text="Sync(uint256,uint256)").hex().removeprefix("0x")
POOL_CREATED_AERO = "0x" + Web3.keccak(
    text="PoolCreated(address,address,bool,address,uint256)"
).hex().removeprefix("0x")


def aero_volatile_amount_out(amount_in: int, reserve_in: int, reserve_out: int, fee_bps: int) -> int:
    """Pool.getAmountOut for volatile pools: fee taken from the input, then x*y=k."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    amount_in -= (amount_in * fee_bps) // 10_000
    return (amount_in * reserve_out) // (reserve_in + amount_in)


class AerodromeAdapter(DexAdapter):
    kind = "aerodrome_v2"
    dex_kind = DexKind.AERODROME_V2
    step_gas = 120_000

    def discovery_calls(self, token_a: str, token_b: str) -> list[tuple[Call, dict[str, Any]]]:
        return [
            (
                self.chain.make_call(
                    self.cfg.factory, abis.AERO_FACTORY, "getPool", token_a, token_b, stable
                ),
                {"stable": stable},
            )
            for stable in (False, True)
        ]

    def make_pool(self, address: str, token0: str, token1: str, meta: dict[str, Any]) -> Pool:
        return Pool(
            self.name,
            self.kind,
            checksum(address),
            checksum(token0),
            checksum(token1),
            0,
            bool(meta["stable"]),
        )

    def fee_calls(self, pool: Pool) -> list[Call]:
        return [
            self.chain.make_call(self.cfg.factory, abis.AERO_FACTORY, "getFee", pool.address, pool.stable)
        ]

    def apply_fee(self, pool: Pool, results: Sequence[tuple[bool, Any]]) -> None:
        ok, fee = results[0]
        if ok:
            pool.fee = int(fee)

    def creation_event_topic(self) -> str | None:
        return POOL_CREATED_AERO

    def decode_creation_log(self, log: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]] | None:
        t0 = checksum("0x" + log["topics"][1].hex()[-40:])
        t1 = checksum("0x" + log["topics"][2].hex()[-40:])
        stable = int(log["topics"][3].hex(), 16) == 1
        data = bytes(log["data"])
        return checksum("0x" + data[12:32].hex()), t0, t1, {"stable": stable}

    def state_calls(self, pool: Pool) -> list[Call]:
        return [self.chain.make_call(pool.address, abis.AERO_POOL, "getReserves")]

    def apply_state(self, pool: Pool, results: Sequence[tuple[bool, Any]], block: int) -> None:
        ok, value = results[0]
        if ok:
            pool.reserve0, pool.reserve1 = int(value[0]), int(value[1])
            pool.state_block = block

    def change_topics(self) -> list[str]:
        return [SYNC_AERO]

    def marginal_rate(self, pool: Pool, token_in: str) -> float:
        r_in, r_out = (
            (pool.reserve0, pool.reserve1) if pool.is_token0(token_in) else (pool.reserve1, pool.reserve0)
        )
        if r_in == 0 or r_out == 0:
            return 0.0
        fee_mult = 1 - pool.fee / 10_000
        if not pool.stable:
            return (r_out / r_in) * fee_mult
        # x^3*y + y^3*x = k on decimal-normalised reserves: dy/dx = (3x^2*y + y^3) / (x^3 + 3x*y^2)
        d0, d1 = 10**pool.decimals0, 10**pool.decimals1
        d_in, d_out = (d0, d1) if pool.is_token0(token_in) else (d1, d0)
        x, y = r_in / d_in, r_out / d_out
        dydx = (3 * x * x * y + y**3) / (x**3 + 3 * x * y * y)
        return dydx * fee_mult * d_out / d_in

    def quote_local(self, pool: Pool, token_in: str, amount_in: int) -> int | None:
        if pool.stable:
            return None
        r_in, r_out = (
            (pool.reserve0, pool.reserve1) if pool.is_token0(token_in) else (pool.reserve1, pool.reserve0)
        )
        return aero_volatile_amount_out(amount_in, r_in, r_out, pool.fee)

    def quote_call(self, pool: Pool, token_in: str, amount_in: int) -> Call:
        return self.chain.make_call(
            pool.address, abis.AERO_POOL, "getAmountOut", int(amount_in), checksum(token_in)
        )

    def has_liquidity(self, pool: Pool) -> bool:
        return pool.reserve0 > 0 and pool.reserve1 > 0

    def step(self, pool: Pool, token_in: str, min_out: int) -> StepTuple:
        return (
            int(self.dex_kind),
            self.cfg.router,
            checksum(token_in),
            checksum(pool.other(token_in)),
            0,
            pool.stable,
            self.cfg.factory,
            int(min_out),
        )
