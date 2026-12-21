"""Base-fork tests: real Aave V3, Uniswap V3/V2, Aerodrome and SushiSwap contracts at a pinned block.

Needs a Base RPC; `make e2e-fork` picks a free public one with `arbbot rpc-probe` and exports BASE_RPC_URL.
Skipped (never passed) only when no endpoint is available.
"""

from __future__ import annotations

import os

import pytest
from sim.anvil import Anvil
from sim.fork import DEADLINE, run_induced_arb, wrap_weth
from web3 import Web3

from arbbot import abis
from arbbot.chain import Chain
from arbbot.config import DEFAULT_FORK_BLOCK, load_settings
from arbbot.doctor import run_doctor
from arbbot.engine import Engine, EngineContext
from arbbot.registry import load_registry
from arbbot.store import Store

pytestmark = pytest.mark.fork

RPC = os.environ.get("BASE_RPC_URL")
FORK_BLOCK = int(os.environ.get("ARBBOT_FORK_BLOCK", DEFAULT_FORK_BLOCK))

if not RPC:
    pytest.skip(
        "BASE_RPC_URL not set (run via `make e2e-fork`, which selects one with `arbbot rpc-probe`)",
        allow_module_level=True,
    )


@pytest.fixture(scope="module")
def fork() -> Anvil:
    with Anvil(fork_url=RPC, fork_block=FORK_BLOCK, startup_timeout_s=180) as node:
        yield node


def test_doctor_passes_on_fork(fork: Anvil) -> None:
    reg = load_registry("base")
    checks = run_doctor(reg, Chain(fork.url, reg.multicall3))
    failed = [c.line() for c in checks if not c.ok]
    assert not failed, "\n".join(failed)


def test_quote_accuracy_against_onchain_and_real_swaps(fork: Anvil, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Adapter quotes must equal (1) the protocol's own quote function and (2) the output of a real swap."""
    reg = load_registry("base")
    chain = Chain(fork.url, reg.multicall3, timeout=300)
    settings = load_settings(mode="paper", network="base", rpc_url=fork.url, db_path=tmp_path / "q.sqlite")
    engine = Engine(EngineContext(settings, reg, chain, Store(tmp_path / "q.sqlite")))
    block = chain.block_number()
    engine.bootstrap(block)
    engine._refresh(list(engine.pools.values()), block)

    weth, usdc = reg.weth.lower(), reg.usd_token.lower()
    pools = [
        p
        for p in engine.pools.values()
        if {p.token0.lower(), p.token1.lower()} == {weth, usdc} and engine.adapters[p.dex].has_liquidity(p)
    ]
    kinds = {p.kind for p in pools}
    assert {"uniswap_v3", "aerodrome_v2", "uniswap_v2"} <= kinds, kinds

    trader = Web3.to_checksum_address(fork.w3.eth.accounts[3])
    wrap_weth(fork, reg, trader, 50 * 10**18)
    checked = 0
    for pool in pools:
        adapter = engine.adapters[pool.dex]
        for amount in (10**16, 10**18, 123_456_789_012_345_679):  # 0.01, 1 and an odd 0.1234... WETH
            quote = engine.quoter.quote_many([(pool, reg.weth, amount)], block)[0]
            # (1) protocol's own quote
            if pool.kind == "uniswap_v2":
                ref = chain.call(
                    adapter.cfg.router, abis.UNI_V2_ROUTER, "getAmountsOut", amount, [reg.weth, reg.usd_token]
                )[1]
            elif pool.kind == "aerodrome_v2":
                ref = chain.call(pool.address, abis.AERO_POOL, "getAmountOut", amount, reg.weth)
            else:
                ref = chain.call(
                    adapter.cfg.quoter,
                    abis.UNI_V3_QUOTER_V2,
                    "quoteExactInputSingle",
                    (reg.weth, reg.usd_token, amount, pool.fee, 0),
                )[0]
            assert quote == ref, f"{pool.label} {pool.address}: adapter {quote} != protocol {ref}"
            # (2) a real swap through the real router, then roll back
            snap = fork.snapshot()
            out = _real_swap(fork, reg, adapter, pool, trader, amount)
            fork.revert(snap)
            assert quote == out, f"{pool.label} {pool.address}: quote {quote} != real swap {out}"
            checked += 1
    assert checked == 3 * len(pools)


def _real_swap(node: Anvil, reg, adapter, pool, who: str, amount: int) -> int:  # type: ignore[no-untyped-def]
    w3 = node.w3
    weth = w3.eth.contract(address=reg.weth, abi=abis.ERC20)
    usdc = w3.eth.contract(address=reg.usd_token, abi=abis.ERC20)
    router = adapter.cfg.router
    w3.eth.wait_for_transaction_receipt(weth.functions.approve(router, amount).transact({"from": who}))
    before = usdc.functions.balanceOf(who).call()
    if pool.kind == "uniswap_v2":
        fn = w3.eth.contract(address=router, abi=abis.UNI_V2_ROUTER).functions.swapExactTokensForTokens(
            amount, 0, [reg.weth, reg.usd_token], who, DEADLINE
        )
    elif pool.kind == "aerodrome_v2":
        fn = w3.eth.contract(address=router, abi=abis.AERO_ROUTER).functions.swapExactTokensForTokens(
            amount, 0, [(reg.weth, reg.usd_token, pool.stable, adapter.cfg.factory)], who, DEADLINE
        )
    else:
        fn = w3.eth.contract(address=router, abi=abis.SWAP_ROUTER_02).functions.exactInputSingle(
            (reg.weth, reg.usd_token, pool.fee, who, amount, 0, 0)
        )
    r = w3.eth.wait_for_transaction_receipt(fn.transact({"from": who}))
    assert r["status"] == 1
    return int(usdc.functions.balanceOf(who).call() - before)


def test_induced_arbitrage_with_real_aave_and_routers(tmp_path) -> None:  # type: ignore[no-untyped-def]
    r = run_induced_arb(RPC, FORK_BLOCK, tmp_path / "fork.sqlite")  # type: ignore[arg-type]
    print("\n" + "\n".join(r.summary_lines()))
    assert r.executed, "the engine did not take the induced gap"
    opps = {o["id"]: o for o in r.opportunities}
    realized: dict[str, int] = {}
    for e in r.executed:
        o = opps[e["opportunity_id"]]
        assert int(e["realized_profit"]) > 0
        assert int(e["realized_profit"]) == int(o["simulated_profit"]), (
            "on-chain result differs from simulation"
        )
        assert int(e["realized_profit"]) == int(e["predicted_profit"]), "quote differs from on-chain result"
        assert int(e["realized_net"]) > 0, "net of gas must be positive"
        sym = e["borrow_symbol"]
        realized[sym] = realized.get(sym, 0) + int(e["realized_profit"])
    for sym, delta in r.bot_deltas.items():
        assert delta == realized.get(sym, 0), f"{sym}: chain {delta} != db {realized.get(sym, 0)}"


def test_sender_never_signs_for_real_base(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Pointed straight at the real Base RPC, no non-live configuration may produce a signer."""
    from sim.anvil import DEV_KEYS

    from arbbot.config import LIVE_OPT_IN_PHRASE
    from arbbot.execution.sender import Sender, SendGuardError

    reg = load_registry("base")
    chain = Chain(RPC, reg.multicall3)  # type: ignore[arg-type]
    assert chain.chain_id == 8453
    configs = [dict(mode=m) for m in ("scenario", "fork", "paper", "live")]  # live without the opt-in phrase
    configs += [
        dict(mode=m, live=LIVE_OPT_IN_PHRASE) for m in ("scenario", "fork", "paper")
    ]  # phrase, wrong mode
    configs += [dict(mode="live", live="yes")]  # wrong phrase
    for cfg in configs:
        settings = load_settings(network="base", rpc_url=RPC, db_path=tmp_path / "x.sqlite", **cfg)
        with pytest.raises(SendGuardError):
            Sender(chain, settings, DEV_KEYS[1])
