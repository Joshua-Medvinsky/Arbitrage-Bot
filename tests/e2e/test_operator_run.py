"""What an operator does, with the commands they would type: deploy with the forge script, start ``arbbot run``
as its own process against a chain that keeps producing blocks, and watch it take a gap when one opens.

The scenario tests drive the engine block by block from inside the test; nothing here does. The process polls,
reads its settings from the environment, signs, sends and reconciles on its own.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from sim.anvil import Anvil
from sim.deploy import SimEnv, deploy_environment

from arbbot.store import Store

pytestmark = pytest.mark.e2e

REPO = Path(__file__).resolve().parents[2]


def _env(**extra: str) -> dict[str, str]:
    """A clean environment: none of the developer's own ARBBOT_* / BASE_* settings leak in."""
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("ARBBOT_", "BASE_"))}
    return {**keep, "PYTHONPATH": f"{REPO}:{REPO / 'bot'}", **extra}


def _run_cmd(*args: str) -> list[str]:
    return [sys.executable, "-m", "arbbot.cli", "run", *args]


@pytest.fixture()
def market(tmp_path: Path) -> Iterator[tuple[SimEnv, Path]]:
    with Anvil(base_fee_wei=100_000_000) as node:
        registry = tmp_path / "registry-local.json"
        env = deploy_environment(node, registry_out=registry)
        env.add_v2_liquidity("SushiV2", "WETH", "USDC", 1000, 3_000_000)
        env.add_v2_liquidity("UniV2B", "WETH", "USDC", 1000, 3_000_000)
        raw = json.loads(registry.read_text())
        raw["executor"] = None  # the operator deploys their own
        registry.write_text(json.dumps(raw))
        yield env, registry


def test_deploy_then_run_takes_a_gap_on_its_own(market: tuple[SimEnv, Path], tmp_path: Path) -> None:
    env, registry = market
    node, owner, hot = (
        env.node,
        env.roles["lp"],
        env.roles["bot"],
    )  # a cold owner; the bot only has the hot key
    r = subprocess.run(
        [
            "forge",
            "script",
            "script/Deploy.s.sol",
            "--rpc-url",
            node.url,
            "--private-key",
            env.keys["bot"],
            "--broadcast",
        ],
        cwd=REPO / "contracts",
        env=_env(AAVE_POOL=env.lender, EXECUTOR_OWNER=owner, EXECUTOR_OPERATOR=hot),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
    executor = next(ln.split()[-1] for ln in r.stdout.splitlines() if ln.strip().startswith("ArbExecutor 0x"))

    db = tmp_path / "run.sqlite"
    proc = subprocess.Popen(
        _run_cmd("--registry", str(registry), "--duration", "60"),
        cwd=tmp_path,
        env=_env(
            ARBBOT_RPC_URL=node.url,
            ARBBOT_PRIVATE_KEY=env.keys["bot"],
            ARBBOT_EXECUTOR_ADDRESS=executor,
            ARBBOT_DB_PATH=str(db),
            ARBBOT_POLL_INTERVAL_S="0.1",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait(lambda: db.exists() and _last_block(db) is not None, proc, "bot never processed a block")
        usdc_before, weth_before = env.balance("USDC", owner), env.balance("WETH", owner)
        assert Store.open_readonly(db).executions() == []  # the pools agree, so it must sit still

        env.swap("SushiV2", "WETH", "USDC", 30)  # a whale opens a gap; nobody tells the bot
        _wait(lambda: _settled(db, node), proc, "bot never settled a trade")
    finally:
        proc.send_signal(signal.SIGINT)
        out = proc.communicate(timeout=20)[0]
    (e, *_rest) = Store.open_readonly(db).executions()
    assert e["status"] == "success", f"{e}\n{out[-2000:]}"
    gained = {
        "USDC": env.balance("USDC", owner) - usdc_before,
        "WETH": env.balance("WETH", owner) - weth_before,
    }
    booked = Store.open_readonly(db).realized_by_token()
    for sym, delta in gained.items():
        assert delta == sum(v for a, v in booked.items() if a.lower() == env.token(sym).lower())
    assert max(gained.values()) > 0
    assert env.balance("USDC", hot) == env.balance("WETH", hot) == 0, "profit belongs to the cold owner"
    assert env.keys["bot"].removeprefix("0x") not in out, "the private key must never be printed"


def test_run_refuses_to_start_half_configured(market: tuple[SimEnv, Path], tmp_path: Path) -> None:
    env, registry = market
    base = {"ARBBOT_PRIVATE_KEY": env.keys["bot"], "ARBBOT_RPC_URL": env.node.url}
    cases = [
        ({"ARBBOT_RPC_URL": env.node.url}, "ARBBOT_PRIVATE_KEY is required", 2),
        ({"ARBBOT_PRIVATE_KEY": env.keys["bot"]}, "needs an explicit endpoint", 2),
        (base, "needs a deployed ArbExecutor", 2),
        ({**base, "ARBBOT_EXECUTOR_ADDRESS": "0x123"}, "not an address", 2),
        ({**base, "ARBBOT_EXECUTOR_ADDRESS": "0x" + "ab" * 20}, "no contract at", 2),
        ({**base, "ARBBOT_EXECUTOR_ADDRESS": env.weth}, "is not an ArbExecutor", 2),
        (
            {**base, "ARBBOT_EXECUTOR_ADDRESS": env.executor, "ARBBOT_PRIVATE_KEY": env.keys["whale"]},
            "neither the owner",
            2,
        ),
    ]
    for extra, message, code in cases:
        r = subprocess.run(
            _run_cmd("--registry", str(registry), "--duration", "1"),
            cwd=tmp_path,
            env=_env(**extra),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert (r.returncode, message in r.stderr) == (code, True), r.stderr[-800:]


def _last_block(db: Path) -> int | None:
    try:
        return Store.open_readonly(db).status().get("last_block")
    except Exception:  # tables not created yet
        return None


def _settled(db: Path, node: Anvil) -> bool:
    node.mine()  # the chain keeps moving, as a real one does
    return any(e["status"] != "pending" for e in Store.open_readonly(db).executions())


def _wait(done, proc: subprocess.Popen[str], what: str, timeout: float = 45) -> None:  # type: ignore[no-untyped-def]
    deadline = time.time() + timeout
    while not done():
        assert proc.poll() is None, f"arbbot run exited early: {proc.communicate()[0][-2000:]}"
        assert time.time() < deadline, what
        time.sleep(0.1)
