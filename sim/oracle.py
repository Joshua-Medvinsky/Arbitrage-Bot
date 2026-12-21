"""Independent ground truth for scenarios: which arbitrage windows really existed at a block.

Deliberately shares no code with the bot's quoting, sizing or cost logic. Every leg is priced by the
protocol itself (Router02.getAmountsOut, QuoterV2) at the block in question, so if the engine is blind to a
pool, a pair or a whole block, the tests can tell: the oracle still sees the window.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Any

from arbbot.chain import checksum
from sim.deploy import SimEnv

#: A window counts only if it clears this much after pool fees, price impact and flash premium. It is far
#: above the gas cost of any scenario (~$0.10), so borderline rounding can never create a false "missed".
MIN_WINDOW_USD = 1.0
#: Reference prices of the hermetic market (every pool is seeded within a few percent of these).
USD_PRICE = {"WETH": 3000.0, "USDC": 1.0, "DAI": 1.0}
SIZES_USD = [10 * (25_000 ** (i / 11)) for i in range(12)]  # geometric, $10 .. $250k (the bot's bounds)


@dataclass(frozen=True)
class Window:
    block: int
    borrow: str  # token address, lower case
    buy: str  # pool address, lower case
    sell: str
    profit_usd: float  # best over the size grid: a lower bound on the true optimum


@dataclass(frozen=True)
class _Pool:
    dex: str
    address: str
    tokens: frozenset[str]
    fee: int | None  # V3 only


class Oracle:
    def __init__(self, env: SimEnv, pools: list[dict[str, Any]]) -> None:
        self.env = env
        self.pools: list[_Pool] = []
        for p in pools:
            a, b = p["pair"]
            if a not in env.tokens or b not in env.tokens:
                continue  # a token that is not allowlisted is never a legitimate window
            ta, tb = env.token(a), env.token(b)
            if env.dexes[p["dex"]]["kind"] == "uniswap_v2":
                addr = env.dex_contract(p["dex"], "factory_v2").functions.getPair(ta, tb).call()
                self.pools.append(_Pool(p["dex"], addr.lower(), frozenset((a, b)), None))
            else:
                addr = env.dex_contract(p["dex"], "factory_v3").functions.getPool(ta, tb, p["fee"]).call()
                self.pools.append(_Pool(p["dex"], addr.lower(), frozenset((a, b)), p["fee"]))
        lender = env.w3.eth.contract(address=checksum(env.lender), abi=[_PREMIUM_ABI])
        self.premium_bps = int(lender.functions.FLASHLOAN_PREMIUM_TOTAL().call())

    def _quote(self, pool: _Pool, sym_in: str, sym_out: str, amount: int, block: int) -> int:
        a, b = self.env.token(sym_in), self.env.token(sym_out)
        if pool.fee is None:
            router = self.env.dex_contract(pool.dex, "router_v2")
            return int(router.functions.getAmountsOut(amount, [a, b]).call(block_identifier=block)[-1])
        quoter = self.env.dex_contract(pool.dex, "quoter")
        params = (a, b, amount, pool.fee, 0)
        return int(quoter.functions.quoteExactInputSingle(params).call(block_identifier=block)[0])

    def windows(self, block: int) -> list[Window]:
        found = []
        for buy, sell in itertools.permutations(self.pools, 2):
            if buy.tokens != sell.tokens:
                continue
            for borrow in sorted(buy.tokens):
                (mid,) = buy.tokens - {borrow}
                best = self._best_profit_usd(buy, sell, borrow, mid, block)
                if best >= MIN_WINDOW_USD:
                    found.append(
                        Window(block, self.env.token(borrow).lower(), buy.address, sell.address, best)
                    )
        return found

    def _best_profit_usd(self, buy: _Pool, sell: _Pool, borrow: str, mid: str, block: int) -> float:
        unit = 10 ** self.env.decimals[self.env.token(borrow).lower()]
        best = 0.0
        for usd in SIZES_USD:
            amount = int(usd / USD_PRICE[borrow] * unit)
            out = self._quote(sell, mid, borrow, self._quote(buy, borrow, mid, amount, block), block)
            premium = -(-(amount * self.premium_bps) // 10_000)
            profit = (out - amount - premium) / unit * USD_PRICE[borrow]
            if profit < best:
                break  # profit is concave in size: past the peak (or never positive), larger is only worse
            best = profit
        return best


_PREMIUM_ABI = {
    "name": "FLASHLOAN_PREMIUM_TOTAL",
    "type": "function",
    "stateMutability": "view",
    "inputs": [],
    "outputs": [{"name": "", "type": "uint128"}],
}
