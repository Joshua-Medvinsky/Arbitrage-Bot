"""API contract on a synthetic database: endpoints, big-int encoding, WebSocket snapshot, read-only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arbbot import store as S
from arbbot.api import create_app
from arbbot.config import load_settings
from arbbot.store import Store


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "api.sqlite"
    st = Store(path)
    st.set_status(
        mode="scenario",
        chain_id=31337,
        last_block=42,
        rpc_ok=True,
        config=load_settings(mode="scenario").public_view(),
    )
    base = dict(
        cycle_id="c",
        pair="USDC/WETH",
        route="USDC->WETH on A | WETH->USDC on B",
        pools=["0xa", "0xb"],
        borrow_token="0xusdc",
        borrow_symbol="USDC",
        borrow_decimals=6,
    )
    st.add_opportunity(block=40, **base, status=S.REJECTED, reason=S.NO_EDGE, detail="gap 3 bps")
    oid = st.add_opportunity(
        block=41, **base, amount=2**100, gross_profit=5_000_000, status=S.PENDING, tx_hash="0xabc"
    )
    st.add_execution(
        opportunity_id=oid,
        tx_hash="0xabc",
        status="pending",
        borrow_token="0xusdc",
        borrow_symbol="USDC",
        borrow_decimals=6,
        amount=2**100,
        predicted_profit=5_000_000,
    )
    st.update_execution(
        "0xabc",
        status="success",
        block=41,
        realized_profit=5_000_000,
        realized_net=4_000_000,
        realized_net_usd=4.0,
    )
    st.update_opportunity(oid, status=S.EXECUTED)
    st.close()
    return path


def test_rest_endpoints(db: Path) -> None:
    c = TestClient(create_app(db))
    assert c.get("/api/health").json() == {"ok": True, "db": True}
    s = c.get("/api/status").json()
    assert s["status"]["chain_id"] == 31337 and s["status"]["last_block"] == 42
    assert s["counts"] == {S.REJECTED: 1, S.EXECUTED: 1}
    assert s["rejections"] == {S.NO_EDGE: 1}
    assert s["cumulative_net_usd"] == 4.0
    assert s["realized"] == [
        {
            "token": "0xusdc",
            "symbol": "USDC",
            "decimals": 6,
            "success": 1,
            "reverted": 0,
            "realized_profit": "5000000",
            "net_usd": 4.0,
        }
    ]
    opps = c.get("/api/opportunities").json()["items"]
    assert [o["status"] for o in opps] == [S.EXECUTED, S.REJECTED]  # newest first
    assert opps[0]["amount"] == str(2**100)  # big ints survive JSON as strings
    assert (
        c.get("/api/opportunities", params={"status": "rejected"}).json()["items"][0]["reason"] == S.NO_EDGE
    )
    ex = c.get("/api/executions").json()["items"]
    assert ex[0]["tx_hash"] == "0xabc" and ex[0]["realized_profit"] == "5000000"
    pnl = c.get("/api/pnl").json()
    assert pnl["series"][-1]["cumulative_usd"] == 4.0
    cfg = c.get("/api/config").json()
    assert (
        cfg["read_only"] is True
        and cfg["config"]["mode"] == "scenario"
        and cfg["config"]["live_enabled"] is False
    )
    assert not any("key" in k or "rpc" in k for k in cfg["config"])


def test_websocket_pushes_snapshot(db: Path) -> None:
    with TestClient(create_app(db, ws_interval_s=0.05)).websocket_connect("/ws") as ws:
        msg = ws.receive_json()
    assert msg["type"] == "snapshot"
    assert msg["executions"][0]["tx_hash"] == "0xabc"
    assert msg["pnl"]["cumulative_net_usd"] == 4.0
    assert msg["status"]["last_block"] == 42


def test_api_is_read_only(db: Path) -> None:
    c = TestClient(create_app(db))
    for method in ("post", "put", "patch", "delete"):
        assert getattr(c, method)("/api/config").status_code == 405
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        Store.open_readonly(db).set_status(mode="live")


def test_missing_database_is_reported(tmp_path: Path) -> None:
    c = TestClient(create_app(tmp_path / "nope.sqlite"))
    assert c.get("/api/health").json()["db"] is False
    assert c.get("/api/status").status_code == 503
