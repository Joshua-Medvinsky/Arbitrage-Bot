"""Scenario 9 (api_and_dashboard): rerun scenario 1 with ``arbbot api`` up.

REST and WebSocket must report exactly the opportunity / execution / PnL values that are in the database
and on the chain, and the built dashboard (driven by Playwright in a real browser) must show the execution
row and the PnL figure.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx2 as httpx
import pytest
import uvicorn
import websockets
from sim.anvil import free_port
from sim.scenario import ScenarioResult, run_scenario

from arbbot.api import create_app
from arbbot.store import Store

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]
FRONTEND = REPO / "frontend"
DIST = FRONTEND / "dist"


def usd(v: float) -> str:
    """Same rendering as the dashboard (Intl en-US currency, 2 decimals)."""
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"


def human(raw: int, decimals: int, max_frac: int = 6) -> str:
    whole, frac = divmod(abs(raw), 10**decimals)
    f = str(frac).rjust(decimals, "0")[:max_frac].rstrip("0")
    return ("-" if raw < 0 else "") + f"{whole:,}" + (f".{f}" if f else "")


@pytest.fixture(scope="module")
def scenario(tmp_path_factory: pytest.TempPathFactory) -> ScenarioResult:
    r = run_scenario("profitable_v2_v2", tmp_path_factory.mktemp("s9") / "s9.sqlite")
    print("\n" + "\n".join(r.summary_lines()))
    assert len(r.executed) == 1
    return r


@pytest.fixture(scope="module")
def api(scenario: ScenarioResult) -> Iterator[str]:
    if not (DIST / "index.html").is_file():
        pytest.fail("frontend/dist is missing: run `make frontend` (npm ci && npm run build) first")
    port = free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(scenario.db_path, static_dir=DIST, ws_interval_s=0.2),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/api/health", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield base
    server.should_exit = True
    t.join(timeout=5)


def test_rest_matches_database_and_chain(scenario: ScenarioResult, api: str) -> None:
    db = Store.open_readonly(scenario.db_path)
    ex_db = db.executions()
    ex_api = httpx.get(f"{api}/api/executions").json()["items"]
    assert ex_api == ex_db
    opp_api = httpx.get(f"{api}/api/opportunities", params={"limit": 1000}).json()["items"]
    assert opp_api == db.opportunities(limit=1000)

    (e,) = [x for x in ex_api if x["status"] == "success"]
    sym = e["borrow_symbol"]
    # the chain: the bot's balance moved by exactly the realised profit the API reports
    assert int(e["realized_profit"]) == scenario.bot_deltas[sym] > 0
    opp = next(o for o in opp_api if o["id"] == e["opportunity_id"])
    assert opp["status"] == "executed" and opp["tx_hash"] == e["tx_hash"]
    assert int(opp["simulated_profit"]) == int(e["realized_profit"]) == int(e["predicted_profit"])

    status = httpx.get(f"{api}/api/status").json()
    assert status["counts"] == db.count_opportunities()
    assert status["rejections"] == db.rejection_reasons()
    assert (
        status["cumulative_net_usd"] == pytest.approx(db.cumulative_net_usd())
        and status["cumulative_net_usd"] > 0
    )
    assert status["status"]["chain_id"] == 31337
    pnl = httpx.get(f"{api}/api/pnl").json()
    assert pnl["series"] == db.pnl_series()
    assert pnl["series"][-1]["cumulative_usd"] == pytest.approx(e["realized_net_usd"])
    (tok,) = pnl["realized"]
    assert int(tok["realized_profit"]) == scenario.bot_deltas[sym]
    cfg = httpx.get(f"{api}/api/config").json()
    assert cfg["config"]["mode"] == "scenario" and cfg["config"]["live_enabled"] is False


def test_websocket_snapshot_matches_database(scenario: ScenarioResult, api: str) -> None:
    async def first_snapshot() -> dict:
        async with websockets.connect(api.replace("http", "ws") + "/ws") as ws:
            return json.loads(await asyncio.wait_for(ws.recv(), timeout=10))

    snap = asyncio.run(first_snapshot())
    db = Store.open_readonly(scenario.db_path)
    assert snap["type"] == "snapshot"
    assert snap["executions"] == db.executions(limit=100)
    assert snap["opportunities"] == db.opportunities(limit=100)
    assert snap["pnl"]["series"] == db.pnl_series()
    assert snap["cumulative_net_usd"] == pytest.approx(db.cumulative_net_usd())
    assert snap["counts"] == db.count_opportunities()


def test_dashboard_in_a_real_browser(scenario: ScenarioResult, api: str) -> None:
    npx = shutil.which("npx")
    assert npx, "node/npx is required for the Playwright check"
    (e,) = scenario.executed
    total = Store.open_readonly(scenario.db_path).cumulative_net_usd()
    env = {
        **os.environ,
        "DASHBOARD_URL": api,
        "EXPECT_TX": e["tx_hash"],
        "EXPECT_PNL": usd(total),
        "EXPECT_REALIZED": human(int(e["realized_profit"]), int(e["borrow_decimals"])),
        "EXPECT_ROUTE": next(o["route"] for o in scenario.opportunities if o["id"] == e["opportunity_id"]),
        "EXPECT_EXECUTED": "1",
    }
    r = subprocess.run(
        [npx, "playwright", "test"], cwd=FRONTEND, env=env, capture_output=True, text=True, timeout=180
    )
    print(r.stdout[-3000:])
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert "1 passed" in r.stdout
