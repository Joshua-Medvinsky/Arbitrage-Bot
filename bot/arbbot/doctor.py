"""Verify every address in a registry against the chain it claims to describe."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from web3.types import BlockIdentifier

from arbbot import abis
from arbbot.chain import Chain
from arbbot.registry import Registry

AAVE_RESERVES = abis.fn("getReservesList", [], [abis._p("address[]")])


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def line(self) -> str:
        return f"{'PASS' if self.ok else 'FAIL'}  {self.name:52} {self.detail}"


def run_doctor(reg: Registry, chain: Chain, block: BlockIdentifier = "latest") -> list[Check]:
    checks: list[Check] = []

    def check(name: str, fn: Any) -> None:
        try:
            ok, detail = fn()
        except Exception as e:  # any RPC/decoding failure is a failed check
            ok, detail = False, f"{type(e).__name__}: {str(e)[:120]}"
        checks.append(Check(name, bool(ok), str(detail)))

    def code(addr: str) -> tuple[bool, str]:
        n = len(chain.w3.eth.get_code(addr, block_identifier=block))  # type: ignore[arg-type]
        return n > 0, f"{n} bytes"

    check("multicall3 has code", lambda: code(reg.multicall3))
    if reg.gas_price_oracle:
        check(
            "GasPriceOracle.getL1Fee works",
            lambda: (
                (
                    v := chain.call(
                        reg.gas_price_oracle, abis.GAS_PRICE_ORACLE, "getL1Fee", b"\x00" * 200, block=block
                    )
                )
                > 0,
                f"{v} wei/200B",
            ),
        )
    check(
        "flash lender FLASHLOAN_PREMIUM_TOTAL",
        lambda: (
            (v := chain.call(reg.flash_lender, abis.AAVE_POOL, "FLASHLOAN_PREMIUM_TOTAL", block=block))
            <= 100,
            f"{v} bps",
        ),
    )

    reserves: set[str] = set()
    if reg.flash_lender_kind == "aave_v3":
        try:
            reserves = {
                a.lower()
                for a in chain.call(reg.flash_lender, [AAVE_RESERVES], "getReservesList", block=block)
            }
        except Exception:
            reserves = set()

    for t in reg.tokens:

        def tok(t: Any = t) -> tuple[bool, str]:
            sym = chain.call(t.address, abis.ERC20, "symbol", block=block)
            dec = chain.call(t.address, abis.ERC20, "decimals", block=block)
            return sym == t.symbol and dec == t.decimals, f"symbol={sym!r} decimals={dec}"

        check(f"token {t.symbol} identity", tok)
        if reg.flash_lender_kind == "aave_v3":
            check(
                f"token {t.symbol} flash_loanable matches Aave reserves",
                lambda t=t: (
                    (t.address.lower() in reserves) == t.flash_loanable,
                    f"reserve={t.address.lower() in reserves} flag={t.flash_loanable}",
                ),
            )

    usdc, weth = reg.usd_token, reg.weth
    for d in reg.dexes:
        check(f"{d.name} factory has code", lambda d=d: code(d.factory))
        check(f"{d.name} router has code", lambda d=d: code(d.router))
        if d.kind == "uniswap_v2":
            check(
                f"{d.name} router.factory() == factory",
                lambda d=d: (
                    (f := chain.call(d.router, abis.UNI_V2_ROUTER, "factory", block=block)).lower()
                    == d.factory.lower(),
                    f,
                ),
            )
            check(
                f"{d.name} router.WETH() == weth",
                lambda d=d: (
                    (w := chain.call(d.router, abis.UNI_V2_ROUTER, "WETH", block=block)).lower()
                    == weth.lower(),
                    w,
                ),
            )
            check(
                f"{d.name} WETH/USDC pair belongs to factory",
                lambda d=d: _pair_ok(chain, d.factory, weth, usdc, block),
            )
        elif d.kind == "uniswap_v3":
            check(
                f"{d.name} router.factory() == factory",
                lambda d=d: (
                    (f := chain.call(d.router, abis.SWAP_ROUTER_02, "factory", block=block)).lower()
                    == d.factory.lower(),
                    f,
                ),
            )
            check(
                f"{d.name} router.WETH9() == weth",
                lambda d=d: (
                    (w := chain.call(d.router, abis.SWAP_ROUTER_02, "WETH9", block=block)).lower()
                    == weth.lower(),
                    w,
                ),
            )
            if d.quoter:
                check(
                    f"{d.name} quoter.factory() == factory",
                    lambda d=d: (
                        (f := chain.call(d.quoter, abis.UNI_V3_QUOTER_V2, "factory", block=block)).lower()
                        == d.factory.lower(),
                        f,
                    ),
                )
            check(
                f"{d.name} WETH/USDC 0.05% pool belongs to factory",
                lambda d=d: _v3_pool_ok(chain, d.factory, weth, usdc, block),
            )
        elif d.kind == "aerodrome_v2":
            check(
                f"{d.name} router.defaultFactory() == factory",
                lambda d=d: (
                    (f := chain.call(d.router, abis.AERO_ROUTER, "defaultFactory", block=block)).lower()
                    == d.factory.lower(),
                    f,
                ),
            )
            check(
                f"{d.name} router.weth() == weth",
                lambda d=d: (
                    (w := chain.call(d.router, abis.AERO_ROUTER, "weth", block=block)).lower()
                    == weth.lower(),
                    w,
                ),
            )
            check(
                f"{d.name} WETH/USDC volatile pool belongs to factory",
                lambda d=d: _aero_pool_ok(chain, d.factory, weth, usdc, block),
            )
    if reg.executor:
        check("executor has code", lambda: code(reg.executor or ""))
    return checks


def _pair_ok(chain: Chain, factory: str, a: str, b: str, block: BlockIdentifier) -> tuple[bool, str]:
    pair = chain.call(factory, abis.UNI_V2_FACTORY, "getPair", a, b, block=block)
    if int(pair, 16) == 0:
        return True, "no WETH/USDC pair (ok: factory answered)"
    f = chain.call(pair, abis.UNI_V2_PAIR, "factory", block=block)
    return f.lower() == factory.lower(), f"pair {pair}"


def _v3_pool_ok(chain: Chain, factory: str, a: str, b: str, block: BlockIdentifier) -> tuple[bool, str]:
    pool = chain.call(factory, abis.UNI_V3_FACTORY, "getPool", a, b, 500, block=block)
    f = chain.call(pool, abis.UNI_V3_POOL, "factory", block=block)
    return f.lower() == factory.lower(), f"pool {pool}"


def _aero_pool_ok(chain: Chain, factory: str, a: str, b: str, block: BlockIdentifier) -> tuple[bool, str]:
    pool = chain.call(factory, abis.AERO_FACTORY, "getPool", a, b, False, block=block)
    f = chain.call(pool, abis.AERO_POOL, "factory", block=block)
    return f.lower() == factory.lower(), f"pool {pool}"
