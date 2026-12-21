"""What goes wrong when a bot runs for real: lost responses, lagging and rate-limited endpoints, dropped
transactions, restarts, stalls, dust pools. Each test reproduces a bug found in review and states the correct
behaviour.

Hermetic: local anvil + dev keys, or pure functions. Nothing here enables the live opt-in or uses a network.
Pool numbers marked "Base" were read from Base at block 73,408,941 (2026-12-21).
"""

from __future__ import annotations

import http.server
import itertools
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import requests
from sim.anvil import Anvil
from sim.deploy import SimEnv, deploy_environment
from web3.providers.rpc import HTTPProvider

from arbbot import store as S
from arbbot.chain import Chain, FailoverHTTPProvider
from arbbot.config import load_settings
from arbbot.dexes import Pool, make_adapter
from arbbot.engine import Engine, EngineContext
from arbbot.execution import sender as sender_mod
from arbbot.execution.sender import Sender
from arbbot.execution.simulator import SimResult
from arbbot.registry import load_registry, registry_from_dict
from arbbot.store import Store, WrongChainDatabase
from arbbot.strategy.costs import PriceBook
from arbbot.strategy.cycles import Cycle
from arbbot.strategy.sizing import Quoter, optimise_size

BASE_FEE = 100_000_000


# ------------------------------------------------------------------------------------------------ helpers
@pytest.fixture
def env() -> Iterator[SimEnv]:
    """Two WETH/USDC V2 pools that agree on 3000 USDC/WETH; ``open_gap`` moves one of them."""
    with Anvil(base_fee_wei=BASE_FEE) as node:
        e = deploy_environment(node)
        e.add_v2_liquidity("SushiV2", "WETH", "USDC", 1000, 3_000_000)
        e.add_v2_liquidity("UniV2B", "WETH", "USDC", 1000, 3_000_000)
        for _ in range(4):
            e.prepare_swap("SushiV2", "WETH", 20, "whale")
        node.rpc("evm_setAutomine", [False])
        node.mine()
        yield e


def open_gap(env: SimEnv, amount: float = 20) -> int:
    env.send_swap("SushiV2", "WETH", "USDC", amount, "whale")
    return env.node.mine()


def make_engine(
    env: SimEnv, db: Path, *, urls: list[str] | None = None, paper: bool = False, **settings: Any
) -> Engine:
    reg = registry_from_dict(env.registry)
    urls = urls or [env.node.url]
    s = load_settings(
        mode="paper" if paper else "scenario", network="local", rpc_url=urls[0], db_path=db, **settings
    )
    chain = Chain(urls, reg.multicall3)
    sender = None if paper else Sender(chain, s, env.keys["bot"])
    return Engine(EngineContext(s, reg, chain, Store(db), sender, None if paper else reg.executor))


def poll(engine: Engine, block: int) -> Exception | None:
    """One iteration of Engine.run(): exceptions are logged and the loop goes on."""
    try:
        engine.on_block(block)
    except Exception as exc:
        return exc
    return None


def patch_rpc(monkeypatch: pytest.MonkeyPatch, handler: Callable[..., Any]) -> None:
    """Intercept the bot's requests only: ``handler(forward, method, params)``."""
    real = HTTPProvider.make_request

    def make_request(self: HTTPProvider, method: Any, params: Any) -> Any:
        if not isinstance(self, FailoverHTTPProvider):
            return real(self, method, params)
        return handler(lambda p=params: real(self, method, p), method, params)

    monkeypatch.setattr(HTTPProvider, "make_request", make_request)


def bot_nonce(env: SimEnv) -> int:
    return int(env.w3.eth.get_transaction_count(env.roles["bot"]))


# ------------------------------------------------------------------------------------ sending / receipts
@pytest.mark.parametrize("lost", ["first", "every"])
def test_tx_is_recorded_when_the_send_response_is_lost(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """The node accepts eth_sendRawTransaction but the HTTP response times out. The failover provider re-sends
    the same bytes, the node answers "already known", and Sender.send() raises: a live transaction with no row."""
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    block, sends, before = open_gap(env), [], bot_nonce(env)

    def lossy(forward: Any, method: str, _params: Any) -> Any:
        resp = forward()
        if method == "eth_sendRawTransaction":
            sends.append(resp)
            if len(sends) == 1 or lost == "every":
                raise requests.ReadTimeout("response lost")
        return resp

    patch_rpc(monkeypatch, lossy)
    exc = poll(engine, block)
    poll(engine, env.node.mine())
    assert bot_nonce(env) == before + 1, "precondition: the transaction was mined"
    rows = engine.store.executions()
    assert [r["status"] for r in rows] == ["success"], f"mined tx not in the store; poll raised {exc!r}"


def test_dropped_tx_does_not_lock_its_pools_forever(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sender remembers its last nonce for a few seconds. On a fast machine the drop happens inside that
    # window, so keep the memory on throughout: the next send must not skip the dropped nonce.
    monkeypatch.setattr(sender_mod, "NONCE_MEMORY_S", 1e9)
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    engine.on_block(open_gap(env))
    (tx,) = engine.store.pending_executions()
    env.node.rpc("anvil_dropTransaction", [tx["tx_hash"]])
    env.node.rpc("anvil_mine", [hex(1500)])  # five minutes of Base blocks
    engine.on_block(env.node.mine())  # mine() also restores the pinned base fee
    engine.on_block(open_gap(env, 1))  # the gap is still there and the pool is touched again
    engine.on_block(env.node.mine())
    ok = [e for e in engine.store.executions() if e["status"] == "success"]
    newest = engine.store.opportunities(limit=1)[0]
    assert ok, f"pools still locked: newest opportunity is {newest['status']}/{newest['reason']}"


def test_restart_with_a_pending_tx_still_accounts_for_gas_and_usd(env: SimEnv, tmp_path: Path) -> None:
    """reconcile() runs before bootstrap(), so after a restart it prices the receipt with an empty PriceBook."""
    db = tmp_path / "a.sqlite"
    first = make_engine(env, db)
    first.on_block(env.w3.eth.block_number)
    first.on_block(open_gap(env))
    assert len(first.store.pending_executions()) == 1
    first.store.close()

    restarted = make_engine(env, db)
    restarted.on_block(env.node.mine())
    (row,) = restarted.store.executions()
    assert row["status"] == "success" and int(row["gas_cost_wei"]) > 0
    assert int(row["gas_cost_token"]) > 0, "gas was booked as free"
    assert row["realized_net_usd"] is not None, "PnL has no USD value, so the kill switch counts it as $0"


def test_failed_send_leaves_a_row(env: SimEnv, tmp_path: Path) -> None:
    """A wallet without gas money: every send is refused by the node and nothing says so in the store."""
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    env.node.set_balance(env.roles["bot"], 0)
    exc = poll(engine, open_gap(env))
    poll(engine, env.node.mine())
    st = engine.store.status()
    assert engine.store.opportunities(), f"send failed with {exc!r}; no row, and rpc_ok={st['rpc_ok']}"


def test_two_sends_in_one_block_use_distinct_nonces(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node (or load balancer) whose "pending" count does not include a transaction sent milliseconds ago."""
    engine = make_engine(env, tmp_path / "a.sqlite")

    def no_pending(forward: Any, method: str, params: Any) -> Any:
        return forward((params[0], "latest")) if method == "eth_getTransactionCount" else forward()

    patch_rpc(monkeypatch, no_pending)
    sender = engine.ctx.sender
    assert sender is not None
    a = sender.send(env.roles["deployer"], b"", 30_000, BASE_FEE)
    try:
        b = sender.send(env.roles["deployer"], b"\x01", 30_000, BASE_FEE)
    except Exception as exc:
        pytest.fail(f"second send reused nonce {a.nonce}: {exc}")
    assert b.nonce == a.nonce + 1


def test_never_sends_when_its_own_simulation_is_below_min_profit(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After simulation the gas estimate rises and minProfit is raised, but it is compared with the (older)
    quote, not with the simulated profit: the transaction sent must revert with InsufficientProfit."""
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    real = engine._simulate

    def stale(calldata: bytes, block: int) -> SimResult:
        sim = real(calldata, block)
        assert sim.ok and sim.gas is not None
        min_profit = int.from_bytes(calldata[4 + 96 : 4 + 128], "big")
        return SimResult(True, profit=min_profit, gas=sim.gas)  # still passes the bar it was simulated with

    monkeypatch.setattr(engine, "_simulate", stale)
    engine.on_block(open_gap(env))
    for o in engine.store.opportunities():
        if o["status"] == S.PENDING:
            assert int(o["simulated_profit"]) >= int(o["min_profit"]), "sent a transaction that must revert"


# --------------------------------------------------------------------------------- lost blocks / failover
def test_logs_from_a_lagging_endpoint_are_not_treated_as_complete(env: SimEnv, tmp_path: Path) -> None:
    """Preferred endpoint is one block behind the endpoint that reported the head. Its eth_getLogs answers for
    the blocks it has, the engine marks the whole range as seen, and the touched pool is never evaluated."""
    head = env.w3.eth.block_number
    with Anvil(fork_url=env.node.url, fork_block=head) as lagging:
        engine = make_engine(env, tmp_path / "a.sqlite", urls=[lagging.url, env.node.url])
        engine.on_block(head)
        block = open_gap(env)
        assert lagging.w3.eth.block_number == block - 1
        cool = engine.chain.provider._cool_until
        cool[0] = time.monotonic() + 60  # throttled (429) when asked for the head...
        assert engine.chain.block_number() == block
        cool[0] = 0.0  # ...and available again for the next request
        poll(engine, block)
        cool[0] = time.monotonic() + 600  # healthy endpoint from here on
        for _ in range(3):
            poll(engine, env.node.mine())
        assert engine.store.executions(), (
            "gap never evaluated: the Sync log of its block was silently skipped"
        )


def test_null_block_from_a_lagging_endpoint_fails_over(env: SimEnv, tmp_path: Path) -> None:
    """eth_getBlockByNumber for a block the endpoint does not have is {"result": null}, not an error."""
    head = env.w3.eth.block_number
    with Anvil(fork_url=env.node.url, fork_block=head) as lagging:
        chain = Chain([lagging.url, env.node.url], env.multicall)
        block = env.node.mine()
        assert chain.base_fee(block) == BASE_FEE


def test_rpc_error_during_evaluation_does_not_lose_the_opportunity(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """last_block is advanced before evaluate(), so an error there discards every touched pair of the range."""
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    real, calls = engine.chain.base_fee, []

    def flaky(block: Any = "latest") -> int:
        calls.append(block)
        if len(calls) == 1:
            raise requests.ConnectionError("all endpoints throttled")
        return real(block)

    monkeypatch.setattr(engine.chain, "base_fee", flaky)
    assert isinstance(poll(engine, open_gap(env)), requests.ConnectionError)
    for _ in range(5):  # RPC healthy again, gap still open
        assert poll(engine, env.node.mine()) is None
    assert engine.store.executions(), "gap is still open but its pair is never evaluated again"


def test_recovers_after_a_stall_longer_than_the_getlogs_range_limit(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = 1000  # blocks; providers differ (500 to 10,000 is usual). 1,000 blocks = 200 s of Base

    def capped(forward: Any, method: str, params: Any) -> Any:
        if method == "eth_getLogs":
            span = int(params[0]["toBlock"], 16) - int(params[0]["fromBlock"], 16) + 1
            if span > limit:
                err = {"code": -32602, "message": f"exceed maximum block range: {limit}"}
                return {"jsonrpc": "2.0", "id": 1, "error": err}
        return forward()

    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    patch_rpc(monkeypatch, capped)
    env.node.rpc("anvil_mine", [hex(limit + 200)])  # laptop asleep / RPC outage for four minutes
    errors = [poll(engine, env.node.mine()) for _ in range(5)]
    assert engine.last_block == env.w3.eth.block_number, f"stuck for good: {errors[-1]!r}"


def test_fails_over_when_an_endpoint_answers_200_with_html(env: SimEnv) -> None:
    class Html(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b"<html>upstream temporarily unavailable</html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a: Any) -> None: ...

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Html)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        chain = Chain([f"http://127.0.0.1:{srv.server_port}", env.node.url], env.multicall)
        try:
            assert chain.block_number() == env.w3.eth.block_number
        except Exception as exc:
            pytest.fail(f"healthy second endpoint never tried: {exc!r}")
    finally:
        srv.shutdown()


# ------------------------------------------------------------------------------------------ paper mode
def test_paper_counts_one_gap_once(env: SimEnv, tmp_path: Path) -> None:
    """A sending engine executes one route per pool and marks the mirror route in_flight; paper counts both."""
    engine = make_engine(env, tmp_path / "a.sqlite", paper=True)
    engine.on_block(env.w3.eth.block_number)
    engine.on_block(open_gap(env))
    would = [o for o in engine.store.opportunities() if o["status"] == S.WOULD_EXECUTE]
    total = sum(o["predicted_net_usd"] for o in would)
    assert len(would) == 1, f"one gap reported as {len(would)} trades worth ${total:.2f} in total"


def test_paper_reports_rpc_failure_as_sim_unavailable(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint without state-override support (or an outage) is not a reverted simulation."""

    def no_override(forward: Any, method: str, params: Any) -> Any:
        if method == "eth_call" and len(params) > 2:
            err = {"code": -32602, "message": "too many arguments, want at most 2"}
            return {"jsonrpc": "2.0", "id": 1, "error": err}
        return forward()

    engine = make_engine(env, tmp_path / "a.sqlite", paper=True)
    engine.on_block(env.w3.eth.block_number)
    patch_rpc(monkeypatch, no_override)
    engine.on_block(open_gap(env))
    reasons = {o["reason"] for o in engine.store.opportunities()}
    assert reasons == {S.SIM_UNAVAILABLE}, f"profitable gap recorded as {reasons}"


# ------------------------------------------------------------------------------------- prices and limits
BASE = load_registry("base")
TOK = {t.symbol: t for t in BASE.tokens}


_ids = itertools.count(1)


def _v2(a: str, b: str, ra: int, rb: int, stable: bool = False, kind: str = "aerodrome_v2") -> Pool:
    """Constant-product (or stable) pool with raw reserves given in the order (a, b)."""
    x, y = TOK[a], TOK[b]
    if x.key > y.key:
        x, y, ra, rb = y, x, rb, ra
    dex = "Aerodrome" if kind == "aerodrome_v2" else "UniswapV2"
    p = Pool(dex, kind, f"0x{next(_ids):040x}", x.address, y.address, 30, stable)
    p.reserve0, p.reserve1, p.decimals0, p.decimals1 = ra, rb, x.decimals, y.decimals
    return p


def test_a_dust_pool_does_not_set_the_usd_price() -> None:
    """Base: the only weETH/USDC pool is an Aerodrome pool holding $11, and PriceBook prefers any direct
    pool to the $5.5M weETH/WETH + $422M WETH/USDC route. Selling 0.02 weETH ($33) into it moves the "price"."""
    deep = [
        _v2("WETH", "USDC", 285_000 * 10**18, 422_000_000 * 10**6),
        _v2("weETH", "WETH", 3_380 * 10**18, 3_751 * 10**18),
    ]
    true_price = 422_000_000 / 285_000 * 3_751 / 3_380
    we, usdc = 3_360_156_553_008_753, 5_510_601  # the pool's real reserves: $5.51 a side
    sold = 20_000_000_000_000_000
    dust = _v2("weETH", "USDC", we + sold, we * usdc // (we + sold))
    book = PriceBook([*deep, dust], TOK["WETH"], TOK["USDC"])
    cap = 250_000.0
    hi = book.usd_to_token(cap, TOK["weETH"])
    assert hi is not None
    real_usd = hi / 10**18 * true_price
    assert real_usd <= cap * 1.05, f"max_borrow_usd={cap:,.0f} allows a ${real_usd:,.0f} loan"


def test_price_book_uses_the_stable_curve_for_stable_pools() -> None:
    """x3y+y3x pools do not trade at reserve1/reserve0. Base: weETH/cbETH "mid" is 0.60, the market is 0.97."""
    pool = _v2("USDC", "USDbC", 3_000_000 * 10**6, 1_000_000 * 10**6, stable=True)
    book = PriceBook([pool], TOK["WETH"], TOK["USDC"])
    adapter = make_adapter(BASE.dex("Aerodrome"), Chain("http://127.0.0.1:1", BASE.multicall3))
    marginal = adapter.marginal_rate(pool, TOK["USDbC"].address) / (1 - pool.fee_fraction)
    assert book.rate(TOK["USDbC"], TOK["USDC"]) == pytest.approx(marginal, rel=0.01)


def test_largest_allowed_size_passes_the_live_cap() -> None:
    """When the best size is max_borrow_usd, float rounding (_geometric overshoots ``hi``, and token -> USD is not
    the inverse of USD -> token) puts borrow_usd a hair above the cap. Sender._check_live_caps then raises
    SendGuardError, which Engine.run re-raises: the bot exits on its best trade."""
    cap = 250_000.0
    chain = Chain("http://127.0.0.1:1", BASE.multicall3)
    quoter = Quoter(chain, {d.name: make_adapter(d, chain) for d in BASE.dexes})
    weth, wst = TOK["WETH"], TOK["wstETH"]
    buy = _v2("WETH", "wstETH", 100_000 * 10**18, 80_000 * 10**18, kind="uniswap_v2")
    sell = _v2("WETH", "wstETH", 106_000 * 10**18, 80_000 * 10**18)
    refused = []
    for usdc in range(3_000_000, 3_000_100):  # 100 consecutive WETH/USDC prices
        price = _v2("WETH", "USDC", 1000 * 10**18, usdc * 10**6)
        book = PriceBook([buy, sell, price], weth, TOK["USDC"])
        lo, hi = book.usd_to_token(10, weth), book.usd_to_token(cap, weth)
        assert lo is not None and hi is not None
        trade = optimise_size(Cycle(weth, wst, buy, sell), quoter, lo, hi, 5)
        assert trade.gross_profit > 0 and trade.amount > hi * (1 - 1e-12), "precondition: capped trade"
        usd = book.to_usd(trade.amount, weth)
        assert usd is not None
        if usd > cap:  # the comparison in Sender._check_live_caps
            refused.append(usd)
    assert not refused, f"{len(refused)}/100 profitable max-size trades would stop the bot ({refused[0]!r})"


# ------------------------------------------------------------------------------- long runs and restarts
def test_a_log_the_fleet_served_late_is_still_seen(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One public URL is many nodes: the head can come from one and an incomplete log answer from another, with
    no second endpoint to compare against. The next poll must pick up what was left out, and only once."""
    engine = make_engine(env, tmp_path / "a.sqlite")
    engine.on_block(env.w3.eth.block_number)
    hide = [True]

    def partial(forward: Any, method: str, _params: Any) -> Any:
        resp = forward()
        return {**resp, "result": []} if method == "eth_getLogs" and hide[0] else resp

    patch_rpc(monkeypatch, partial)
    engine.on_block(open_gap(env))
    assert engine.store.opportunities() == [], "precondition: the event was hidden from the bot"
    hide[0] = False
    engine.on_block(env.node.mine())
    assert len(engine.store.pending_executions()) == 1
    engine.on_block(env.node.mine())
    rows = len(engine.store.opportunities())
    for _ in range(3):  # nothing new happens: the overlap must not re-trigger old events
        engine.on_block(env.node.mine())
    assert len(engine.store.opportunities()) == rows


def test_log_queries_never_reach_behind_the_first_block(
    env: SimEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On an anvil fork, a query that reaches behind the fork block is forwarded to the upstream RPC on every
    poll. Upstream rate-limits it, and the bot was stuck."""
    start, asked = env.w3.eth.block_number, []

    def spy(forward: Any, method: str, params: Any) -> Any:
        if method == "eth_getLogs":
            asked.append(int(params[0]["fromBlock"], 16))
        return forward()

    engine = make_engine(env, tmp_path / "a.sqlite", log_overlap_blocks=5)
    patch_rpc(monkeypatch, spy)
    engine.on_block(start)
    for _ in range(12):
        engine.on_block(env.node.mine())
    assert min(asked) == start + 1
    assert asked[-1] == start + 12 - 5, "later queries overlap by the configured amount"


def test_a_reverted_trade_is_looked_at_again(env: SimEnv, tmp_path: Path) -> None:
    """After a revert the gap can still be open while no pool emits an event to say so."""
    engine = make_engine(env, tmp_path / "a.sqlite", gas_limit_multiplier=0.5)  # first try runs out of gas
    engine.on_block(env.w3.eth.block_number)
    engine.on_block(open_gap(env))
    engine.settings.gas_limit_multiplier = 1.25
    engine.on_block(env.node.mine())
    engine.on_block(env.node.mine())
    assert [e["status"] for e in reversed(engine.store.executions())] == ["reverted", "success"]


def test_restart_keeps_the_pools_of_a_pending_tx_locked(env: SimEnv, tmp_path: Path) -> None:
    db = tmp_path / "a.sqlite"
    first = make_engine(env, db)
    first.on_block(env.w3.eth.block_number)
    first.on_block(open_gap(env))
    first.store.close()
    env.node.rpc("anvil_dropAllTransactions")  # still pending as far as the bot knows
    restarted = make_engine(env, db)
    restarted.on_block(env.node.mine())
    assert len(restarted.store.executions()) == 1, "sent a second trade into the same pools"
    assert restarted.store.opportunities(limit=1)[0]["reason"] == S.IN_FLIGHT


def test_a_database_belongs_to_one_chain(env: SimEnv, tmp_path: Path) -> None:
    """Fork profits in the same file would offset live losses in the kill switch."""
    db = tmp_path / "a.sqlite"
    make_engine(env, db).on_block(env.w3.eth.block_number)
    make_engine(env, db).on_block(env.w3.eth.block_number)  # same chain again: fine
    with pytest.raises(WrongChainDatabase, match="belongs to local:31337"):
        make_engine(env, db, paper=True).on_block(env.w3.eth.block_number)


def test_pools_created_while_running_are_found(env: SimEnv, tmp_path: Path) -> None:
    engine = make_engine(env, tmp_path / "a.sqlite", rediscover_blocks=20)
    engine.on_block(env.w3.eth.block_number)
    before = set(engine.pools)
    env.node.set_automine(True)
    env.add_v2_liquidity("SushiV2", "WETH", "DAI", 100, 300_000)
    env.node.set_automine(False)
    engine.on_block(env.w3.eth.block_number)
    env.node.rpc("anvil_mine", [hex(20)])
    engine.on_block(env.w3.eth.block_number)
    assert len(set(engine.pools) - before) == 1


def test_paper_measures_gas_like_a_real_send(env: SimEnv, tmp_path: Path) -> None:
    """Paper mode used a fixed guess. With the state override it can ask the node, as the signing path does."""
    paper = make_engine(env, tmp_path / "p.sqlite", paper=True)
    paper.on_block(env.w3.eth.block_number)
    real = make_engine(env, tmp_path / "r.sqlite")
    real.on_block(env.w3.eth.block_number)
    block = open_gap(env)
    paper.on_block(block)
    real.on_block(block)
    (would,) = [o for o in paper.store.opportunities() if o["status"] == S.WOULD_EXECUTE]
    (sent,) = [o for o in real.store.opportunities() if o["status"] == S.PENDING]
    assert would["route"] == sent["route"] and would["simulated_profit"] == sent["simulated_profit"]
    assert int(would["gas_cost_token"]) == pytest.approx(int(sent["gas_cost_token"]), rel=0.10)
