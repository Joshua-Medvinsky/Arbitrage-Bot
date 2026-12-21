"""Transaction cost model and token/USD conversion.

All accounting is done in integer base units of the borrowed token. USD figures are for display and for the
USD-denominated config thresholds only.

Cost of one arbitrage transaction on Base (OP stack):
    gas_used * effective_gas_price            (L2 execution)
  + L1 data fee from GasPriceOracle.getL1Fee  (posting the tx bytes to Ethereum)
The flash-loan premium is paid inside the transaction and is already part of the gross profit calculation.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from web3.types import BlockIdentifier

from arbbot import abis
from arbbot.chain import Chain
from arbbot.dexes import Pool
from arbbot.tokens import Token, token_key


@dataclass(frozen=True)
class GasCost:
    gas_units: int
    gas_price_wei: int
    l1_fee_wei: int

    @property
    def l2_wei(self) -> int:
        return self.gas_units * self.gas_price_wei

    @property
    def total_wei(self) -> int:
        return self.l2_wei + self.l1_fee_wei


def effective_gas_price(base_fee_wei: int, priority_fee_wei: int) -> int:
    return base_fee_wei + priority_fee_wei


def l1_fee_wei(
    chain: Chain, oracle: str | None, unsigned_tx: bytes, fallback_wei: int, block: BlockIdentifier = "latest"
) -> int:
    """OP-stack L1 data fee for ``unsigned_tx``; ``fallback_wei`` when ``oracle`` is None (no predeploy).

    The caller decides once whether the oracle exists (Engine.bootstrap), so this is one eth_call.
    """
    if oracle:
        return int(chain.call(oracle, abis.GAS_PRICE_ORACLE, "getL1Fee", unsigned_tx, block=block))
    return fallback_wei


def net_profit(gross_profit: int, gas_cost_in_token: int) -> int:
    """Profit in borrowed-token units after the flash premium (inside gross) and transaction costs."""
    return gross_profit - gas_cost_in_token


class PriceBook:
    """Mid prices between allowlisted tokens: the deepest pool for the pair, or the route through WETH when
    that is deeper. A dust pool must not set the price that limits, floors and PnL are computed with."""

    def __init__(self, pools: Iterable[Pool], weth: Token, usd: Token) -> None:
        self.weth = weth
        self.usd = usd
        self._best: dict[tuple[str, str], Pool] = {}
        for p in pools:
            if p.virtual_reserves()[0] == 0:
                continue
            cur = self._best.get(p.pair_key)
            if cur is None or p.reserve_of(p.pair_key[0]) > cur.reserve_of(cur.pair_key[0]):
                self._best[p.pair_key] = p

    @staticmethod
    def _mid(pool: Pool, token_in: str) -> float:
        r0, r1 = pool.virtual_reserves()
        if r0 == 0 or r1 == 0:
            return 0.0
        if pool.stable:  # x^3*y + y^3*x = k: the price is the slope of the curve, not the reserve ratio
            d0, d1 = 10**pool.decimals0, 10**pool.decimals1
            x, y = r0 / d0, r1 / d1
            p01 = (3 * x * x * y + y**3) / (x**3 + 3 * x * y * y) * d1 / d0
            return p01 if pool.is_token0(token_in) else 1 / p01
        return r1 / r0 if pool.is_token0(token_in) else r0 / r1

    def rate(self, frm: Token, to: Token) -> float | None:
        """Raw units of ``to`` per raw unit of ``frm`` (mid price, no fee)."""
        if frm.key == to.key:
            return 1.0
        pool = self._pool(frm, to)
        if self.weth.key not in (frm.key, to.key):
            p1, p2 = self._pool(frm, self.weth), self._pool(self.weth, to)
            if p1 is not None and p2 is not None:
                r2 = self._mid(p2, self.weth.address)
                via_depth = min(p1.reserve_of(self.weth.address), p2.reserve_of(self.weth.address))
                if pool is None or pool.reserve_of(to.address) < via_depth * r2:  # both in units of ``to``
                    return self._mid(p1, frm.address) * r2
        return None if pool is None else self._mid(pool, frm.address)

    def _pool(self, x: Token, y: Token) -> Pool | None:
        a, b = token_key(x.address), token_key(y.address)
        return self._best.get((a, b) if a < b else (b, a))

    def convert(self, amount: int, frm: Token, to: Token) -> int | None:
        r = self.rate(frm, to)
        return None if r is None else int(amount * r)

    def wei_to_token(self, amount_wei: int, token: Token) -> int | None:
        """Native ETH (wei) priced as WETH."""
        return self.convert(amount_wei, self.weth, token)

    def to_usd(self, amount: int, token: Token) -> float | None:
        r = self.rate(token, self.usd)
        return None if r is None else amount * r / 10**self.usd.decimals

    def usd_to_token(self, usd: float, token: Token) -> int | None:
        """Largest amount worth at most ``usd`` when converted back with :meth:`to_usd`: the two float rates are
        not exact inverses, and the live cap is checked on the converted-back value."""
        r = self.rate(self.usd, token)
        if r is None:
            return None
        amount = int(usd * 10**self.usd.decimals * r)
        while amount > 0 and (self.to_usd(amount, token) or 0.0) > usd:
            amount -= max(1, amount >> 50)
        return amount
