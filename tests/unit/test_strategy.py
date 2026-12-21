"""Cycle enumeration, marginal edge, size optimisation (vs brute force), costs and the price book."""

from __future__ import annotations

import random

import pytest

from arbbot.dexes.base import Pool
from arbbot.dexes.uniswap_v2 import UniswapV2Adapter, v2_amount_out
from arbbot.registry import DexConfig
from arbbot.strategy.costs import GasCost, PriceBook, net_profit
from arbbot.strategy.cycles import Cycle, enumerate_cycles, group_by_pair, marginal_edge
from arbbot.strategy.sizing import Quoter, flash_premium, optimise_size
from arbbot.tokens import Token, TokenRegistry

WETH = Token("0x4200000000000000000000000000000000000006", "WETH", 18)
USDC = Token("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "USDC", 6)
DAI = Token("0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb", "DAI", 18, flash_loanable=False)
TOKENS = TokenRegistry([WETH, USDC, DAI])
PREMIUM = 5


def v2_pool(name: str, addr_byte: str, t0: Token, t1: Token, r0: int, r1: int, fee: int = 30) -> Pool:
    a, b = (t0, t1) if t0.key < t1.key else (t1, t0)
    ra, rb = (r0, r1) if t0.key < t1.key else (r1, r0)
    return Pool(
        name,
        "uniswap_v2",
        "0x" + addr_byte * 20,
        a.address,
        b.address,
        fee,
        reserve0=ra,
        reserve1=rb,
        decimals0=a.decimals,
        decimals1=b.decimals,
    )


def adapters() -> dict[str, UniswapV2Adapter]:
    out = {}
    for n in ("DexA", "DexB", "DexC"):
        out[n] = UniswapV2Adapter(
            DexConfig(n, "uniswap_v2", "0x" + "f" * 40, "0x" + "e" * 40, fee_bps=30), None
        )  # type: ignore[arg-type]
    return out


def gap_pools(gap: float) -> tuple[Pool, Pool]:
    cheap = v2_pool("DexA", "a1", WETH, USDC, 500 * 10**18, 1_500_000 * 10**6)  # 3000 USDC/WETH
    rich = v2_pool("DexB", "b2", WETH, USDC, 400 * 10**18, int(400 * 3000 * (1 + gap)) * 10**6)
    return cheap, rich


def brute_force_best(cycle: Cycle, lo: int, hi: int, n: int = 20_000) -> int:
    best = None
    for i in range(n + 1):
        x = lo + (hi - lo) * i // n
        mid = v2_amount_out(x, *_reserves(cycle.buy, cycle.borrow), cycle.buy.fee)
        back = v2_amount_out(mid, *_reserves(cycle.sell, cycle.mid), cycle.sell.fee)
        g = back - x - flash_premium(x, PREMIUM)
        best = g if best is None or g > best else best
    assert best is not None
    return best


def _reserves(pool: Pool, token_in: Token) -> tuple[int, int]:
    return (
        (pool.reserve0, pool.reserve1) if pool.is_token0(token_in.address) else (pool.reserve1, pool.reserve0)
    )


# ------------------------------------------------------------------ cycles
def test_cycles_only_borrow_flash_loanable_allowlisted_tokens() -> None:
    p1 = v2_pool("DexA", "a1", WETH, DAI, 10**21, 3 * 10**24)
    p2 = v2_pool("DexB", "b2", WETH, DAI, 10**21, 3 * 10**24)
    stranger = Token("0x" + "99" * 20, "USDC", 6)  # calls itself USDC, is not in the allowlist
    p3 = v2_pool("DexA", "c3", WETH, stranger, 10**21, 3 * 10**12)
    p4 = v2_pool("DexB", "d4", WETH, stranger, 10**21, 4 * 10**12)
    cycles = list(enumerate_cycles(group_by_pair([p1, p2, p3, p4]), TOKENS))
    assert {c.borrow.symbol for c in cycles} == {"WETH"}  # DAI is not flash-loanable on Aave Base
    assert all(stranger.key not in (c.borrow.key, c.mid.key) for c in cycles)
    assert len(cycles) == 2  # (p1 -> p2) and (p2 -> p1)


def test_marginal_edge_sign_matches_the_gap() -> None:
    ad = adapters()
    cheap, rich = gap_pools(0.02)
    assert marginal_edge(Cycle(USDC, WETH, cheap, rich), ad, PREMIUM) > 0
    assert marginal_edge(Cycle(USDC, WETH, rich, cheap), ad, PREMIUM) < 0
    cheap, rich = gap_pools(0.004)  # 0.4% gap < 0.3% + 0.3% fees + 0.05% premium
    assert marginal_edge(Cycle(USDC, WETH, cheap, rich), ad, PREMIUM) < 0


# ------------------------------------------------------------------ sizing
@pytest.mark.parametrize("gap", [0.008, 0.02, 0.05, 0.15])
def test_optimiser_finds_brute_force_optimum(gap: float) -> None:
    ad = adapters()
    cheap, rich = gap_pools(gap)
    cycle = Cycle(USDC, WETH, cheap, rich)
    lo, hi = 10 * 10**6, 250_000 * 10**6
    trade = optimise_size(cycle, Quoter(None, ad), lo, hi, PREMIUM)  # type: ignore[arg-type]
    best = brute_force_best(cycle, lo, hi)
    assert trade.gross_profit > 0
    assert trade.gross_profit >= best, f"optimiser {trade.gross_profit} < brute force {best}"
    # and the reported numbers are internally consistent
    assert trade.premium == flash_premium(trade.amount, PREMIUM)
    assert trade.gross_profit == trade.final_out - trade.amount - trade.premium


def test_optimiser_random_markets_never_worse_than_dense_grid() -> None:
    rng = random.Random(3)
    ad = adapters()
    for _ in range(25):
        price = rng.uniform(500, 5000)
        depth_a, depth_b = rng.uniform(5, 5000), rng.uniform(5, 5000)
        gap = rng.uniform(0.007, 0.2)
        cheap = v2_pool("DexA", "a1", WETH, USDC, int(depth_a * 1e18), int(depth_a * price * 1e6))
        rich = v2_pool("DexB", "b2", WETH, USDC, int(depth_b * 1e18), int(depth_b * price * (1 + gap) * 1e6))
        cycle = Cycle(USDC, WETH, cheap, rich)
        lo, hi = 10**6, 250_000 * 10**6
        trade = optimise_size(cycle, Quoter(None, ad), lo, hi, PREMIUM)  # type: ignore[arg-type]
        best = brute_force_best(cycle, lo, hi, n=4_000)
        assert trade.gross_profit >= best * 0.9999 - 1, (price, depth_a, depth_b, gap, trade, best)


def test_no_size_is_profitable_without_edge() -> None:
    ad = adapters()
    cheap, rich = gap_pools(0.004)
    trade = optimise_size(Cycle(USDC, WETH, cheap, rich), Quoter(None, ad), 10**6, 250_000 * 10**6, PREMIUM)  # type: ignore[arg-type]
    assert trade.gross_profit <= 0


# ------------------------------------------------------------------ costs
def test_gas_cost_includes_l2_and_l1() -> None:
    c = GasCost(gas_units=300_000, gas_price_wei=10**7, l1_fee_wei=5 * 10**11)
    assert c.total_wei == 300_000 * 10**7 + 5 * 10**11
    assert GasCost(300_000, 10**7, 0).total_wei < c.total_wei


def test_net_profit_subtracts_costs() -> None:
    assert net_profit(1_000, 300) == 700
    assert net_profit(300, 1_000) == -700


def test_price_book_rates_and_conversions() -> None:
    weth_usdc = v2_pool("DexA", "a1", WETH, USDC, 100 * 10**18, 300_000 * 10**6)  # 3000
    shallow = v2_pool("DexB", "b2", WETH, USDC, 1 * 10**18, 4_000 * 10**6)  # ignored: not the deepest
    weth_dai = v2_pool("DexA", "c3", WETH, DAI, 100 * 10**18, 300_000 * 10**18)
    book = PriceBook([weth_usdc, shallow, weth_dai], WETH, USDC)
    assert book.rate(WETH, USDC) == pytest.approx(3000e6 / 1e18)
    assert book.to_usd(2 * 10**18, WETH) == pytest.approx(6000)
    assert book.usd_to_token(3000, WETH) == pytest.approx(10**18, rel=1e-9)
    assert book.wei_to_token(10**15, USDC) == pytest.approx(3 * 10**6, rel=1e-9)  # 0.001 ETH of gas = $3
    # DAI -> USDC has no direct pool: routed via WETH
    assert book.to_usd(3000 * 10**18, DAI) == pytest.approx(3000)
    assert book.rate(USDC, USDC) == 1.0
