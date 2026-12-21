"""Uniswap V3 (concentrated liquidity). Quotes come from the protocol's own QuoterV2 via eth_call."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from web3 import Web3

from arbbot import abis
from arbbot.chain import Call, checksum
from arbbot.dexes.base import ZERO_ADDRESS, DexAdapter, DexKind, Pool, StepTuple

Q96 = 2**96
SWAP_V3 = "0x" + Web3.keccak(
    text="Swap(address,address,int256,int256,uint160,uint128,int24)"
).hex().removeprefix("0x")
MINT_V3 = "0x" + Web3.keccak(
    text="Mint(address,address,int24,int24,uint128,uint256,uint256)"
).hex().removeprefix("0x")
BURN_V3 = "0x" + Web3.keccak(text="Burn(address,int24,int24,uint128,uint256,uint256)").hex().removeprefix(
    "0x"
)
POOL_CREATED_V3 = "0x" + Web3.keccak(
    text="PoolCreated(address,address,uint24,int24,address)"
).hex().removeprefix("0x")


class UniswapV3Adapter(DexAdapter):
    kind = "uniswap_v3"
    dex_kind = DexKind.UNI_V3
    step_gas = 140_000

    def discovery_calls(self, token_a: str, token_b: str) -> list[tuple[Call, dict[str, Any]]]:
        return [
            (
                self.chain.make_call(self.cfg.factory, abis.UNI_V3_FACTORY, "getPool", token_a, token_b, fee),
                {"fee": fee},
            )
            for fee in self.cfg.fee_tiers
        ]

    def make_pool(self, address: str, token0: str, token1: str, meta: dict[str, Any]) -> Pool:
        return Pool(
            self.name, self.kind, checksum(address), checksum(token0), checksum(token1), int(meta["fee"])
        )

    def creation_event_topic(self) -> str | None:
        return POOL_CREATED_V3

    def decode_creation_log(self, log: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]] | None:
        t0 = checksum("0x" + log["topics"][1].hex()[-40:])
        t1 = checksum("0x" + log["topics"][2].hex()[-40:])
        fee = int(log["topics"][3].hex(), 16)
        data = bytes(log["data"])
        pool = checksum("0x" + data[44:64].hex())
        return pool, t0, t1, {"fee": fee}

    def state_calls(self, pool: Pool) -> list[Call]:
        return [
            self.chain.make_call(pool.address, abis.UNI_V3_POOL, "slot0"),
            self.chain.make_call(pool.address, abis.UNI_V3_POOL, "liquidity"),
        ]

    def apply_state(self, pool: Pool, results: Sequence[tuple[bool, Any]], block: int) -> None:
        (ok0, slot0), (ok1, liq) = results
        if ok0 and ok1:
            pool.sqrt_price_x96, pool.tick = int(slot0[0]), int(slot0[1])
            pool.liquidity = int(liq)
            pool.state_block = block

    def change_topics(self) -> list[str]:
        return [SWAP_V3, MINT_V3, BURN_V3]

    def marginal_rate(self, pool: Pool, token_in: str) -> float:
        if pool.sqrt_price_x96 == 0:
            return 0.0
        price_1_per_0 = (pool.sqrt_price_x96 / Q96) ** 2
        fee_mult = 1 - pool.fee / 1_000_000
        return price_1_per_0 * fee_mult if pool.is_token0(token_in) else fee_mult / price_1_per_0

    def quote_call(self, pool: Pool, token_in: str, amount_in: int) -> Call:
        assert self.cfg.quoter is not None, f"{self.name} has no quoter configured"
        params = (checksum(token_in), checksum(pool.other(token_in)), int(amount_in), pool.fee, 0)
        return self.chain.make_call(self.cfg.quoter, abis.UNI_V3_QUOTER_V2, "quoteExactInputSingle", params)

    def decode_quote(self, value: Any) -> int:
        return int(value[0])

    def has_liquidity(self, pool: Pool) -> bool:
        return pool.liquidity > 0 and pool.sqrt_price_x96 > 0

    def step(self, pool: Pool, token_in: str, min_out: int) -> StepTuple:
        return (
            int(self.dex_kind),
            self.cfg.router,
            checksum(token_in),
            checksum(pool.other(token_in)),
            pool.fee,
            False,
            ZERO_ADDRESS,
            int(min_out),
        )
