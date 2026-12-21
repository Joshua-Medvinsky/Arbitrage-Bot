"""Against a local anvil chain (no network): quotes equal real router swaps, the sender signs only what it
may, and the CLI runs a scenario end to end."""

from __future__ import annotations

import random
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sim.anvil import BLOCK_INTERVAL_S, DEV_KEYS, GENESIS_TIMESTAMP, Anvil
from sim.deploy import SimEnv, deploy_environment
from web3 import Web3

from arbbot.chain import Chain
from arbbot.config import LOCAL_CHAIN_ID, load_settings
from arbbot.engine import Engine, EngineContext
from arbbot.execution.sender import Sender, SendGuardError
from arbbot.registry import registry_from_dict
from arbbot.store import Store

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def env() -> Iterator[SimEnv]:
    with Anvil() as node:
        e = deploy_environment(node)
        e.add_v2_liquidity("SushiV2", "WETH", "USDC", 800, 2_400_000)
        e.add_v2_liquidity("UniV2B", "DAI", "USDC", 50_000, 50_100)
        e.create_v3_pool("UniswapV3", "WETH", "USDC", 3000, 3000)
        e.mint_v3("UniswapV3", "WETH", "USDC", 3000, 300, 900_000)
        e.mint_v3("UniswapV3", "WETH", "USDC", 3000, 100, 300_000, range_pct=3)  # ticks get crossed
        yield e


def test_hermetic_chain_runs_on_a_fixed_timeline(env: SimEnv) -> None:
    """Wall-clock timestamps would make Uniswap's oracle writes, and so gasUsed, vary from run to run."""
    head = env.w3.eth.get_block("latest")
    assert head["timestamp"] == GENESIS_TIMESTAMP + head["number"] * BLOCK_INTERVAL_S
    assert env.w3.eth.get_block(env.node.mine())["timestamp"] == head["timestamp"] + BLOCK_INTERVAL_S


def _engine(env: SimEnv, tmp_path: Path) -> Engine:
    reg = registry_from_dict(env.registry)
    db = tmp_path / "i.sqlite"
    settings = load_settings(mode="scenario", network="local", rpc_url=env.node.url, db_path=db)
    e = Engine(EngineContext(settings, reg, Chain(env.node.url, reg.multicall3), Store(db)))
    e.bootstrap(env.w3.eth.block_number)
    return e


def test_quotes_equal_real_router_swaps(env: SimEnv, tmp_path: Path) -> None:
    engine = _engine(env, tmp_path)
    pools = list(engine.pools.values())
    assert {p.dex for p in pools} == {"SushiV2", "UniV2B", "UniswapV3"}
    rng = random.Random(11)
    checked = 0
    for pool in pools:
        for token_in in (pool.token0, pool.token1):
            ref_in = env._ref(token_in)
            ref_out = env._ref(pool.other(token_in))
            for _ in range(4):
                # odd sizes, up to ~25% of the pool: crosses the +-3% V3 range on the larger ones
                frac = rng.uniform(0.0001, 0.25)
                human = round(frac * pool.reserve_of(token_in) / 10 ** env.decimals[token_in.lower()], 9)
                raw = env.units(ref_in, human)
                quote = engine.quoter.quote_many([(pool, token_in, raw)])[0]
                snap = env.node.snapshot()
                before = env.balance(ref_out, env.roles["whale"])
                env.swap(
                    pool.dex, ref_in, ref_out, human, fee=pool.fee if pool.kind == "uniswap_v3" else None
                )
                got = env.balance(ref_out, env.roles["whale"]) - before
                env.node.revert(snap)
                assert quote == got, f"{pool.label} {ref_in}->{ref_out} {human}: quote {quote} != swap {got}"
                checked += 1
    assert checked == len(pools) * 2 * 4


def test_sender_signs_local_chain_only_and_rechecks_every_send(env: SimEnv) -> None:
    node = env.node
    chain = Chain(node.url, env.multicall)
    sender = Sender(chain, load_settings(mode="scenario"), DEV_KEYS[5])
    assert sender.sign_chain_id == LOCAL_CHAIN_ID
    base_fee = int(env.w3.eth.get_block("latest")["baseFeePerGas"])
    sent = sender.send(env.roles["deployer"], b"", 30_000, base_fee)
    tx = env.w3.eth.get_transaction(sent.tx_hash)
    assert tx["chainId"] == LOCAL_CHAIN_ID
    assert env.w3.eth.wait_for_transaction_receipt(sent.tx_hash)["status"] == 1

    # the endpoint starts claiming to be Base: the next send is refused before anything is signed
    nonce = env.w3.eth.get_transaction_count(sender.address)
    snap = node.snapshot()
    node.rpc("anvil_setChainId", [8453])
    try:
        assert chain.chain_id == 8453
        with pytest.raises(SendGuardError):
            sender.send(env.roles["deployer"], b"", 30_000, base_fee)
        with pytest.raises(SendGuardError):
            Sender(chain, load_settings(mode="scenario"), DEV_KEYS[5])
        assert env.w3.eth.get_transaction_count(sender.address) == nonce
    finally:
        node.rpc("anvil_setChainId", [LOCAL_CHAIN_ID])
        node.revert(snap)


def test_paper_mode_engine_has_no_signer_even_on_a_local_chain(env: SimEnv, tmp_path: Path) -> None:
    with pytest.raises(SendGuardError, match="paper"):
        Sender(Chain(env.node.url, env.multicall), load_settings(mode="paper"), DEV_KEYS[5])


def test_cli_runs_a_scenario(tmp_path: Path) -> None:
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "arbbot.cli",
            "scenario",
            "profitable_v2_v2",
            "--db",
            str(tmp_path / "cli.sqlite"),
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin:" + str(Path.home() / ".foundry/bin"),
            "PYTHONPATH": f"{REPO}:{REPO / 'bot'}",
            "HOME": str(Path.home()),
        },
    )
    assert r.returncode == 0, r.stderr[-2000:]
    assert "SUCCESS" in r.stdout and "realized" in r.stdout
    assert Web3.is_address(r.stdout.split("tx ")[-1].split()[0][:42])
