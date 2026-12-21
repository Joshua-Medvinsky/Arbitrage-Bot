"""Swap math and flash-premium vectors. On-chain agreement is proven separately (integration + fork)."""

from __future__ import annotations

import itertools
import random

import pytest

from arbbot.dexes.aerodrome import aero_volatile_amount_out
from arbbot.dexes.base import Pool
from arbbot.dexes.uniswap_v2 import v2_amount_out
from arbbot.strategy.sizing import flash_premium


def uniswap_v2_library_get_amount_out(amount_in: int, reserve_in: int, reserve_out: int) -> int:
    """UniswapV2Library.getAmountOut, verbatim (997/1000)."""
    amount_in_with_fee = amount_in * 997
    numerator = amount_in_with_fee * reserve_out
    denominator = reserve_in * 1000 + amount_in_with_fee
    return numerator // denominator


def test_v2_bps_form_equals_uniswap_997_form_exactly() -> None:
    rng = random.Random(1)
    for _ in range(20_000):
        a = rng.randrange(1, 10**30)
        r_in = rng.randrange(1, 10**30)
        r_out = rng.randrange(1, 10**30)
        assert v2_amount_out(a, r_in, r_out, 30) == uniswap_v2_library_get_amount_out(a, r_in, r_out)


def test_v2_known_vector() -> None:
    # 1 WETH into a 100 WETH / 300,000 USDC pool at 0.30%
    out = v2_amount_out(10**18, 100 * 10**18, 300_000 * 10**6, 30)
    # (997e18 * 3e11) // (1e23 + 997e18), by hand: 2,961.474103 USDC (~1% impact + 0.3% fee below the mid)
    assert out == 2_961_474_103
    assert v2_amount_out(0, 1, 1, 30) == 0
    assert v2_amount_out(1, 0, 1, 30) == 0


def test_v2_output_is_monotonic_and_concave() -> None:
    r_in, r_out = 1_000 * 10**18, 3_000_000 * 10**6
    outs = [v2_amount_out(x * 10**17, r_in, r_out, 30) for x in range(1, 200)]
    assert all(b > a for a, b in itertools.pairwise(outs))
    deltas = [b - a for a, b in itertools.pairwise(outs)]
    assert all(d2 <= d1 + 1 for d1, d2 in itertools.pairwise(deltas))  # +1: integer rounding


def test_aerodrome_volatile_fee_is_taken_from_input_then_xyk() -> None:
    # Pool.getAmountOut: amountIn -= amountIn * fee / 10000; out = amountIn * rOut / (rIn + amountIn)
    a, r_in, r_out = 123_456_789_012_345_678, 122 * 10**18, 184_953 * 10**6
    after_fee = a - a * 30 // 10_000
    assert aero_volatile_amount_out(a, r_in, r_out, 30) == after_fee * r_out // (r_in + after_fee)
    # Aerodrome rounds the fee DOWN (so the input after fee rounds up); Uniswap keeps the fee as a fraction.
    # On shallow reserves the results differ, so the two formulas must not be conflated:
    assert aero_volatile_amount_out(339_564, 2_531_829, 6_625_039, 30) == 781_389
    assert v2_amount_out(339_564, 2_531_829, 6_625_039, 30) == 781_387


@pytest.mark.parametrize(
    ("amount", "premium"),
    [  # values observed from the real Aave V3 pool on a Base fork (BaseFork.t.sol::test_aavePremiumRoundsUp)
        (84_542_127, 42_272),
        (1_000_100, 501),
        (1_999_999, 1_000),
        (10_000 * 10**6, 5_000_000),
        (1, 1),
        (0, 0),
    ],
)
def test_flash_premium_matches_deployed_aave(amount: int, premium: int) -> None:
    assert flash_premium(amount, 5) == premium


def test_v3_virtual_reserves_reproduce_the_pool_price() -> None:
    # sqrtPriceX96 for price 3000 (token1 per token0, raw units) and some liquidity
    price = 3000
    sqrt_p = int((price**0.5) * 2**96)
    p = Pool(
        "UniswapV3",
        "uniswap_v3",
        "0x" + "11" * 20,
        "0x" + "aa" * 20,
        "0x" + "bb" * 20,
        500,
        sqrt_price_x96=sqrt_p,
        liquidity=10**20,
    )
    r0, r1 = p.virtual_reserves()
    assert r1 / r0 == pytest.approx(price, rel=1e-12)
    assert p.fee_fraction == pytest.approx(0.0005)
