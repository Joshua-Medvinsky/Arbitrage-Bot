"""Paper mode: follow live Base read-only for a while. Proves the pipeline runs against the real chain at
its real pace and that nothing is ever signed. It does NOT prove profitability: on a competitive chain the
expected outcome is that every opportunity is rejected, and thresholds are never lowered to manufacture one.
"""

from __future__ import annotations

import os
import time

import pytest
from sim.anvil import DEV_KEYS

from arbbot import store as S
from arbbot.chain import Chain
from arbbot.config import BASE_CHAIN_ID, DEFAULT_FORK_BLOCK, load_settings
from arbbot.engine import Engine, EngineContext
from arbbot.execution.sender import Sender, SendGuardError
from arbbot.registry import load_registry
from arbbot.rpc_probe import probe
from arbbot.store import Store

pytestmark = pytest.mark.paper

DURATION_S = float(os.environ.get("ARBBOT_PAPER_DURATION", "150"))


@pytest.fixture(scope="module")
def endpoints() -> list[str]:
    explicit = os.environ.get("BASE_RPC_URL")
    urls = [explicit] if explicit else list(load_settings().rpc_urls)
    _, results = probe(urls, DEFAULT_FORK_BLOCK, stop_at_first=False)
    ok = [r.url for r in results if r.ok]
    if not ok:
        pytest.fail(  # not a skip: "could not check" must never look like a pass
            "rpc-probe: every candidate Base endpoint failed:\n" + "\n".join(r.line() for r in results)
        )
    return ok


def test_paper_mode_follows_live_base_and_never_signs(endpoints: list[str], tmp_path) -> None:  # type: ignore[no-untyped-def]
    reg = load_registry("base")
    db = tmp_path / "paper.sqlite"
    chain = Chain(endpoints, reg.multicall3)
    assert chain.chain_id == BASE_CHAIN_ID
    settings = load_settings(mode="paper", network="base", rpc_url=endpoints[0], db_path=db)
    store = Store(db)
    engine = Engine(EngineContext(settings, reg, chain, store, sender=None, executor=None))

    t0 = time.time()
    engine.run(duration_s=DURATION_S)
    elapsed = time.time() - t0
    assert engine.last_block is not None
    first = engine.last_block - engine.blocks_covered + 1
    ts_first = int(chain.w3.eth.get_block(first)["timestamp"])
    ts_last = int(chain.w3.eth.get_block(engine.last_block)["timestamp"])
    lag_s = time.time() - ts_last
    print(
        f"\n[paper] {engine.blocks_processed} head updates covering {engine.blocks_covered} blocks "
        f"({ts_last - ts_first}s of chain time) in {elapsed:.0f}s; final lag {lag_s:.1f}s; "
        f"{chain.provider.failovers} failovers; opportunities {store.count_opportunities()}; "
        f"reasons {store.rejection_reasons()}"
    )

    # it kept up with the chain: block timestamps are the same on every endpoint, unlike their heads
    assert engine.blocks_processed >= 10
    assert ts_last - ts_first >= 0.7 * DURATION_S, "fell behind the chain"
    assert lag_s <= 15, f"finished {lag_s:.0f}s behind the chain"
    assert len(engine.pools) >= 50
    assert store.status().get("rpc_ok") in (True, 1, "1", "True")

    # it never signed and never sent
    assert engine.ctx.sender is None
    assert store.executions() == []
    assert store.pending_executions() == []
    for o in store.opportunities(limit=1_000_000):
        assert o["status"] in (S.REJECTED, S.WOULD_EXECUTE), o
        assert o["tx_hash"] is None
        if o["status"] == S.REJECTED:
            assert o["reason"] in S.REJECTION_REASONS, o
        else:  # would_execute: passed every check including a state-override simulation
            assert o["simulated_profit"] is not None and int(o["predicted_net"]) > 0, o


def test_sender_refuses_live_base_in_paper_mode(endpoints: list[str], tmp_path) -> None:  # type: ignore[no-untyped-def]
    chain = Chain(endpoints, load_registry("base").multicall3)
    settings = load_settings(
        mode="paper", network="base", rpc_url=endpoints[0], db_path=tmp_path / "x.sqlite"
    )
    with pytest.raises(SendGuardError, match="paper mode never signs"):
        Sender(chain, settings, DEV_KEYS[1])
    settings = load_settings(mode="fork", network="base", rpc_url=endpoints[0], db_path=tmp_path / "x.sqlite")
    with pytest.raises(SendGuardError, match="refusing to sign for chain 8453"):
        Sender(chain, settings, DEV_KEYS[1])
