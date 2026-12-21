"""``arbbot`` command line."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any

from arbbot.config import REPO_ROOT, load_settings


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    import warnings

    warnings.filterwarnings("ignore", category=UserWarning, module="eth_utils")


def _db(explicit: str | None, default_name: str = "arbbot.sqlite") -> Path:
    """--db, else ARBBOT_DB_PATH, else data/<default_name>."""
    settings = load_settings()
    if explicit:
        return Path(explicit)
    return settings.db_path if "db_path" in settings.model_fields_set else REPO_ROOT / "data" / default_name


def _pick_rpc(explicit: str | None, fork_block: int | None) -> str:
    from arbbot.rpc_probe import probe

    settings = load_settings()
    if explicit or settings.rpc_url:
        return explicit or settings.rpc_url  # type: ignore[return-value]
    url, results = probe(settings.rpc_urls, fork_block or settings.fork_block)
    for r in results:
        print(r.line())
    if url is None:
        print("rpc-probe: every candidate endpoint failed", file=sys.stderr)
        raise SystemExit(3)
    print(f"rpc-probe: using {url}")
    return url


def _healthy_rpcs(explicit: str | None) -> list[str]:
    """Every endpoint that passes rpc-probe, best first: a read-only follower fails over between them."""
    from arbbot.rpc_probe import probe

    settings = load_settings()
    if explicit or settings.rpc_url:
        return [explicit or settings.rpc_url]  # type: ignore[list-item]
    _, results = probe(settings.rpc_urls, settings.fork_block, stop_at_first=False)
    for r in results:
        print(r.line())
    ok = [r.url for r in results if r.ok]
    if not ok:
        print("rpc-probe: every candidate endpoint failed", file=sys.stderr)
        raise SystemExit(3)
    print(f"rpc-probe: following Base via {len(ok)} endpoint(s), failing over on rate limits")
    return ok


def cmd_rpc_probe(a: argparse.Namespace) -> int:
    from arbbot.rpc_probe import probe

    settings = load_settings()
    urls = [a.rpc] if a.rpc else ([settings.rpc_url] if settings.rpc_url else settings.rpc_urls)
    best, results = probe(urls, a.fork_block or settings.fork_block, stop_at_first=not a.all)
    for r in results:
        print(r.line())
    if best is None:
        print("NO HEALTHY ENDPOINT")
        return 3
    if a.print_url:
        print(best)
    else:
        print(f"selected: {best}")
    return 0


def cmd_doctor(a: argparse.Namespace) -> int:
    from arbbot.chain import Chain
    from arbbot.doctor import run_doctor
    from arbbot.registry import load_registry

    reg = load_registry(a.network, Path(a.registry) if a.registry else None)
    rpc = a.rpc or _pick_rpc(None, a.fork_block)
    chain = Chain(rpc, reg.multicall3)
    checks = run_doctor(reg, chain, a.block if a.block is not None else "latest")
    for c in checks:
        print(c.line())
    failed = [c for c in checks if not c.ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


def cmd_scenario(a: argparse.Namespace) -> int:
    from sim.scenario import all_scenarios, run_scenario

    names = all_scenarios() if a.name == "all" else [a.name]
    for n in names:
        r = run_scenario(n, Path(a.db) if a.db else None)
        print("\n".join(r.summary_lines()))
        print(f"  db: {r.db_path}  ({r.duration_s:.1f}s)\n")
    return 0


def _engine_for(  # type: ignore[no-untyped-def]
    rpc: str | list[str],
    network: str,
    db: Path,
    mode: str,
    sender_key: str | None,
    executor: str | None,
    registry_path: Path | None = None,
):
    from arbbot.chain import Chain
    from arbbot.engine import Engine, EngineContext
    from arbbot.execution.sender import Sender
    from arbbot.registry import load_registry
    from arbbot.store import Store

    primary = rpc if isinstance(rpc, str) else rpc[0]
    settings = load_settings(mode=mode, network=network, rpc_url=primary, db_path=db)
    reg = load_registry(network, registry_path)
    chain = Chain(rpc, reg.multicall3)
    store = Store(db)
    sender = Sender(chain, settings, sender_key) if sender_key else None
    return Engine(EngineContext(settings, reg, chain, store, sender, executor or reg.executor)), store


def cmd_paper(a: argparse.Namespace) -> int:
    """Follow live Base read-only. Never signs."""
    rpc = _healthy_rpcs(a.rpc)
    db = _db(a.db, "paper.sqlite")
    engine, store = _engine_for(rpc, "base", db, "paper", None, None)
    start = time.time()
    engine.run(duration_s=a.duration, max_blocks=a.max_blocks)
    st = store.status()
    counts = store.count_opportunities()
    print(
        f"\npaper run: {engine.blocks_processed} head updates covering {engine.blocks_covered} blocks "
        f"in {time.time() - start:.0f}s, "
        f"{engine.chain.provider.failovers} RPC failovers "
        f"(chain {st.get('last_block')}), pools tracked {len(engine.pools)}"
    )
    print(f"opportunities by status: {counts or '{}'}")
    print(f"rejections by reason:    {store.rejection_reasons() or '{}'}")
    if not counts.get("would_execute"):
        print(
            "No opportunity survived fees, flash premium, gas and simulation during this window. That is the "
            "expected outcome on a competitive, efficiently arbitraged chain; thresholds were NOT lowered."
        )
    print(f"db: {db}")
    return 0


def cmd_scan_once(a: argparse.Namespace) -> int:
    a.duration, a.max_blocks = None, 1
    return cmd_paper(a)


def _executor_problem(engine: Any, executor: str) -> str | None:
    """Why this executor cannot be used by this signer, or None. Otherwise every trade would just revert."""
    from arbbot.abis import executor_abi

    chain, signer = engine.chain, engine.ctx.sender.address
    if not chain.has_code(executor):
        return f"no contract at {executor} on this chain"
    try:
        pool, owner, operator = (
            chain.call(executor, executor_abi(), f) for f in ("AAVE_POOL", "owner", "operator")
        )
    except Exception:
        return f"the contract at {executor} is not an ArbExecutor"
    if pool.lower() != engine.registry.flash_lender.lower():
        return f"ArbExecutor borrows from {pool}, but the registry says {engine.registry.flash_lender}"
    if signer.lower() not in (owner.lower(), operator.lower()):
        return (
            f"signer {signer} is neither the owner ({owner}) nor the operator ({operator}) of the ArbExecutor"
        )
    return None


def cmd_run(a: argparse.Namespace) -> int:
    """Follow a chain with signing enabled. The sender refuses anything but a loopback chain-31337 anvil
    unless ARBBOT_MODE=live and ARBBOT_LIVE=<opt-in phrase> are both set."""
    from web3 import Web3

    from arbbot.execution.sender import SendGuardError
    from arbbot.registry import load_registry

    settings = load_settings()
    if settings.private_key is None:
        print("ARBBOT_PRIVATE_KEY is required for `run`", file=sys.stderr)
        return 2
    rpc = a.rpc or settings.rpc_url
    if not rpc:
        print("`run` needs an explicit endpoint: --rpc, ARBBOT_RPC_URL or BASE_RPC_URL", file=sys.stderr)
        return 2
    registry = Path(a.registry) if a.registry else settings.registry_path
    reg = load_registry("base", registry)
    executor = a.executor or settings.executor_address or reg.executor
    if not executor:
        print(
            "`run` needs a deployed ArbExecutor: --executor or ARBBOT_EXECUTOR_ADDRESS "
            "(deploy one with contracts/script/Deploy.s.sol)",
            file=sys.stderr,
        )
        return 2
    if not Web3.is_address(executor):
        print(f"not an address: --executor {executor!r}", file=sys.stderr)
        return 2
    mode = "live" if settings.mode == "live" else "fork" if reg.network == "base" else "scenario"
    try:
        engine, _ = _engine_for(
            rpc,
            reg.network,
            _db(a.db, "live.sqlite" if mode == "live" else "arbbot.sqlite"),
            mode,
            settings.private_key.get_secret_value(),
            executor,
            registry,
        )
        if problem := _executor_problem(engine, executor):
            print(f"refused: {problem}", file=sys.stderr)
            return 2
        engine.run(duration_s=a.duration)
    except SendGuardError as exc:  # refused at start-up, or a cap / kill switch tripped while running
        print(f"refused: {exc}", file=sys.stderr)
        return 4
    return 0


def cmd_fork_smoke(a: argparse.Namespace) -> int:
    """Start an anvil fork of Base at the pinned block, deploy ArbExecutor, induce a gap and let the bot trade."""
    from sim.fork import run_induced_arb

    fork_block = a.fork_block or load_settings().fork_block
    rpc = _pick_rpc(a.rpc, fork_block)
    r = run_induced_arb(rpc, fork_block, Path(a.db) if a.db else None)
    print("\n".join(r.summary_lines()))
    return 0 if r.executed else 1


def _exit_with_parent(pid: int, interval_s: float = 1.0) -> None:
    """Desktop sidecar: stop serving as soon as the app that launched us is gone (even if it was killed)."""
    import os
    import threading

    def watch() -> None:
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                os._exit(0)
            except PermissionError:
                pass
            time.sleep(interval_s)

    threading.Thread(target=watch, daemon=True, name="parent-watchdog").start()


def cmd_api(a: argparse.Namespace) -> int:
    import os

    import uvicorn

    from arbbot.api import create_app

    if os.environ.get("ARBBOT_PARENT_PID", "").isdigit():
        _exit_with_parent(int(os.environ["ARBBOT_PARENT_PID"]))
    app = create_app(_db(a.db), static_dir=Path(a.static) if a.static else None)
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="arbbot", description="Cross-DEX flash-loan arbitrage bot for Base")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("rpc-probe", help="pick a healthy free public Base RPC")
    s.add_argument("--rpc")
    s.add_argument("--fork-block", type=int, help="default: ARBBOT_FORK_BLOCK, else the pinned block")
    s.add_argument("--all", action="store_true", help="probe every candidate")
    s.add_argument("--print-url", action="store_true", help="print only the selected URL on the last line")
    s.set_defaults(fn=cmd_rpc_probe)

    s = sub.add_parser("doctor", help="verify every registry address on-chain")
    s.add_argument("--network", default="base")
    s.add_argument("--registry")
    s.add_argument("--rpc")
    s.add_argument("--block", type=int)
    s.add_argument("--fork-block", type=int, help="default: ARBBOT_FORK_BLOCK, else the pinned block")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("scenario", help="run a hermetic scenario (or 'all') on a local anvil")
    s.add_argument("name")
    s.add_argument("--db")
    s.set_defaults(fn=cmd_scenario)

    for name, fn, helptext in (
        ("paper", cmd_paper, "follow live Base read-only (never signs)"),
        ("scan-once", cmd_scan_once, "evaluate one live Base block read-only"),
    ):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--rpc")
        s.add_argument("--duration", type=float, default=150.0)
        s.add_argument("--max-blocks", type=int)
        s.add_argument("--db", help="default: ARBBOT_DB_PATH, else data/paper.sqlite")
        s.set_defaults(fn=fn)

    s = sub.add_parser("fork-smoke", help="induced-arbitrage run on an anvil fork of Base")
    s.add_argument("--rpc")
    s.add_argument("--fork-block", type=int, help="default: ARBBOT_FORK_BLOCK, else the pinned block")
    s.add_argument("--db")
    s.set_defaults(fn=cmd_fork_smoke)

    s = sub.add_parser("run", help="follow a chain and trade (local anvil only unless live opt-in)")
    s.add_argument("--rpc")
    s.add_argument("--registry", help="address book (default: ARBBOT_REGISTRY_PATH, else the Base registry)")
    s.add_argument("--executor", help="deployed ArbExecutor (default: ARBBOT_EXECUTOR_ADDRESS)")
    s.add_argument("--duration", type=float)
    s.add_argument("--db", help="default: ARBBOT_DB_PATH, else data/arbbot.sqlite")
    s.set_defaults(fn=cmd_run)

    s = sub.add_parser("api", help="serve the REST/WebSocket API (and the built dashboard)")
    s.add_argument("--db", help="default: ARBBOT_DB_PATH, else data/arbbot.sqlite")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument(
        "--static",
        default=str(REPO_ROOT / "frontend" / "dist"),
        help="built dashboard to serve at / (default: frontend/dist, if built)",
    )
    s.set_defaults(fn=cmd_api)

    a = p.parse_args(argv)
    _setup_logging(a.verbose)
    from arbbot.store import WrongChainDatabase

    try:
        return int(a.fn(a))
    except WrongChainDatabase as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
