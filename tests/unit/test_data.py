"""Registry contents, SQLite store round trips, revert decoding and transaction building."""

from __future__ import annotations

import json

from web3 import Web3

from arbbot import store as S
from arbbot.abis import executor_abi
from arbbot.config import BASE_CHAIN_ID
from arbbot.execution.builder import apply_slippage
from arbbot.execution.simulator import decode_revert
from arbbot.registry import REGISTRY_DIR, load_registry
from arbbot.store import Store

# addresses the old config used that are wrong on Base (see docs/AUDIT.md)
OLD_WRONG = {
    "0xd9aa30e1e5bf8b0e8ad42a0ed0e19ddba0d8acd7",  # "weETH": no code on Base
    "0x80c7dd17b01855a6d2347444a0fcc36136a314de",  # "SushiSwap V3 factory": is the positions NFT
    "0x6b3595068778dd592e39a122f4f5a5cf09c90fe2",  # "SUSHI": Ethereum address, no code on Base
}


def test_base_registry_is_well_formed() -> None:
    reg = load_registry("base")
    assert reg.chain_id == BASE_CHAIN_ID
    assert reg.flash_lender_kind == "aave_v3"
    raw = json.loads((REGISTRY_DIR / "base.json").read_text())
    text = json.dumps(raw).lower()
    for bad in OLD_WRONG:
        assert bad not in text
    addrs = [t.address for t in reg.tokens]
    assert len(addrs) == len({a.lower() for a in addrs})
    assert all(Web3.is_checksum_address(a) for a in addrs)
    assert reg.usd.symbol == "USDC" and reg.usd.decimals == 6
    assert reg.weth_token.decimals == 18
    kinds = {d.kind for d in reg.dexes}
    assert kinds == {"uniswap_v2", "uniswap_v3", "aerodrome_v2"}
    v3 = next(d for d in reg.dexes if d.kind == "uniswap_v3")
    assert v3.quoter and 100 in v3.fee_tiers
    # tokens Aave does not lend on Base are never borrowed
    assert {t.symbol for t in reg.tokens if not t.flash_loanable} >= {"DAI", "AERO"}


def test_store_round_trips_big_integers_and_status(tmp_path) -> None:  # type: ignore[no-untyped-def]
    st = Store(tmp_path / "s.sqlite")
    big = 2**200 + 12345
    oid = st.add_opportunity(
        block=1,
        cycle_id="c",
        pair="WETH/USDC",
        route="r",
        pools=["0xa", "0xb"],
        borrow_token="0xt",
        borrow_symbol="USDC",
        borrow_decimals=6,
        amount=big,
        gross_profit=-5,
        status=S.REJECTED,
        reason=S.NO_EDGE,
    )
    row = st.opportunities()[0]
    assert row["id"] == oid and int(row["amount"]) == big and int(row["gross_profit"]) == -5
    assert json.loads(row["pools"]) == ["0xa", "0xb"]
    assert st.count_opportunities() == {S.REJECTED: 1}
    assert st.rejection_reasons() == {S.NO_EDGE: 1}
    st.set_status(last_block=7, rpc_ok=True)
    assert st.status()["last_block"] == 7


def test_store_execution_lifecycle_and_pnl(tmp_path) -> None:  # type: ignore[no-untyped-def]
    st = Store(tmp_path / "s.sqlite")
    oid = st.add_opportunity(
        block=1,
        cycle_id="c",
        pair="WETH/USDC",
        route="r",
        pools=[],
        borrow_token="0xt",
        borrow_symbol="USDC",
        borrow_decimals=6,
        status=S.PENDING,
        tx_hash="0x01",
    )
    st.add_execution(
        opportunity_id=oid,
        tx_hash="0x01",
        status="pending",
        borrow_token="0xt",
        borrow_symbol="USDC",
        borrow_decimals=6,
        amount=10**9,
        predicted_profit=5 * 10**6,
    )
    assert len(st.pending_executions()) == 1
    st.update_execution(
        "0x01",
        status="success",
        realized_profit=5 * 10**6,
        gas_cost_token=10**6,
        realized_net=4 * 10**6,
        realized_net_usd=4.0,
        block=2,
    )
    assert st.pending_executions() == []
    assert st.realized_by_token() == {"0xt": 5 * 10**6}  # keyed by token address, never symbol
    assert st.cumulative_net_usd() == 4.0
    series = st.pnl_series()
    assert series and series[-1]["cumulative_usd"] == 4.0


def test_decode_revert_custom_errors_strings_and_panics() -> None:
    codec = Web3().codec
    sel = Web3.keccak(text="InsufficientProfit(uint256,uint256)")[:4]
    assert decode_revert(sel + codec.encode(["uint256", "uint256"], [5, 9])) == "InsufficientProfit(5, 9)"
    sel = Web3.keccak(text="UnauthorizedInitiator(address)")[:4]
    who = "0x" + "12" * 20
    assert decode_revert("0x" + (sel + codec.encode(["address"], [who])).hex()).startswith(
        "UnauthorizedInitiator(0x1212"
    )
    err = bytes.fromhex("08c379a0") + codec.encode(
        ["string"], ["UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT"]
    )
    assert decode_revert(err) == "Error('UniswapV2Router: INSUFFICIENT_OUTPUT_AMOUNT')"
    assert decode_revert(bytes.fromhex("4e487b71") + codec.encode(["uint256"], [0x11])) == "Panic(17)"
    assert decode_revert(b"") == "revert(empty)"
    assert {e["name"] for e in executor_abi() if e.get("type") == "error"} >= {
        "UnauthorizedLender",
        "UnauthorizedInitiator",
        "InsufficientProfit",
        "StepOutputTooLow",
    }


def test_apply_slippage_rounds_down_and_bounds() -> None:
    assert apply_slippage(10_000, 100) == 9_900
    assert apply_slippage(10_001, 100) == 9_900
    assert apply_slippage(0, 100) == 0
