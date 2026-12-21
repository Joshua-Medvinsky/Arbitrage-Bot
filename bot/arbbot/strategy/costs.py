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


def l1_fee_wei(chain: Chain, oracle: str | None, unsigned_tx: bytes, fallback_wei: int) -> int:
    """OP-stack L1 data fee for ``unsigned_tx``; ``fallback_wei`` when ``oracle`` is None (no predeploy).

    The caller decides once whether the oracle exists (Engine.bootstrap), so this is one eth_call.
    """
    if oracle:
        return int(chain.call(oracle, abis.GAS_PRICE_ORACLE, "getL1Fee", unsigned_tx))
    return fallback_wei


def net_profit(gross_profit: int, gas_cost_in_token: int) -> int:
    """Profit in borrowed-token units after the flash premium (inside gross) and transaction costs."""
    return gross_profit - gas_cost_in_token


class PriceBook:
    """Mid prices between allowlisted tokens, from the deepest pool for each pair (or via WETH)."""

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
        return r1 / r0 if pool.is_token0(token_in) else r0 / r1

    def rate(self, frm: Token, to: Token) -> float | None:
        """Raw units of ``to`` per raw unit of ``frm`` (mid price, no fee)."""
        if frm.key == to.key:
            return 1.0
        a, b = token_key(frm.address), token_key(to.address)
        pool = self._best.get((a, b) if a < b else (b, a))
        if pool is not None:
            return self._mid(pool, frm.address)
        if self.weth.key not in (frm.key, to.key):
            r1, r2 = self.rate(frm, self.weth), self.rate(self.weth, to)
            if r1 is not None and r2 is not None:
                return r1 * r2
        return None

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
        r = self.rate(self.usd, token)
        return None if r is None else int(usd * 10**self.usd.decimals * r)
