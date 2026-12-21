"""Base-fork harness: anvil fork of Base at a pinned block, real Aave V3 pool, real Uniswap/Aerodrome/Sushi.

``run_induced_arb``: deploy ArbExecutor, let a whale dump WETH on Aerodrome's WETH/USDC pool to open a gap
against the other venues, then run the REAL engine for two blocks and read back what it did.
"""

from __future__ import annotations

import dataclasses
import logging
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from web3 import Web3
from web3.exceptions import Web3RPCError
from web3.types import Wei

from arbbot import abis
from arbbot.abis import forge_artifact
from arbbot.chain import Chain, checksum
from arbbot.config import load_settings
from arbbot.engine import Engine, EngineContext
from arbbot.execution.sender import Sender
from arbbot.registry import Registry, load_registry
from arbbot.store import Store
from arbbot.tokens import TokenRegistry
from sim.anvil import DEV_KEYS, Anvil
from sim.deploy import created_address

log = logging.getLogger("arbbot.sim.fork")

DEADLINE = 2**40


def deploy_executor(node: Anvil, aave_pool: str, owner: str) -> str:
    art = forge_artifact("ArbExecutor")
    dep = node.w3.eth.accounts[0]
    h = (
        node.w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"]["object"])
        .constructor(aave_pool, owner, "0x" + "00" * 20)
        .transact({"from": dep})
    )
    return created_address(node.w3.eth.wait_for_transaction_receipt(h))


def wrap_weth(node: Anvil, reg: Registry, who: str, amount: int) -> None:
    node.set_balance(who, amount + 10**21)
    weth = node.w3.eth.contract(address=checksum(reg.weth), abi=abis.WETH9)
    node.w3.eth.wait_for_transaction_receipt(
        weth.functions.deposit().transact({"from": checksum(who), "value": Wei(amount)})
    )


def aerodrome_swap(
    node: Anvil, reg: Registry, who: str, token_in: str, token_out: str, amount: int, stable: bool = False
) -> int:
    aero = reg.dex("Aerodrome")
    w3 = node.w3
    tin = w3.eth.contract(address=Web3.to_checksum_address(token_in), abi=abis.ERC20)
    tout = w3.eth.contract(address=Web3.to_checksum_address(token_out), abi=abis.ERC20)
    w3.eth.wait_for_transaction_receipt(tin.functions.approve(aero.router, amount).transact({"from": who}))
    before = tout.functions.balanceOf(who).call()
    router = w3.eth.contract(address=checksum(aero.router), abi=abis.AERO_ROUTER)
    route = [(Web3.to_checksum_address(token_in), Web3.to_checksum_address(token_out), stable, aero.factory)]
    r = w3.eth.wait_for_transaction_receipt(
        router.functions.swapExactTokensForTokens(amount, 0, route, who, DEADLINE).transact({"from": who})
    )
    assert r["status"] == 1, "whale swap failed"
    return int(tout.functions.balanceOf(who).call() - before)


@dataclass
class ForkResult:
    fork_block: int
    rpc: str
    dump_weth: int
    dump_usdc_out: int
    opportunities: list[dict[str, Any]]
    executions: list[dict[str, Any]]
    bot_deltas: dict[str, int]
    pools_tracked: int
    duration_s: float

    @property
    def executed(self) -> list[dict[str, Any]]:
        return [e for e in self.executions if e["status"] == "success"]

    def summary_lines(self) -> list[str]:
        kind = "induced arb" if self.dump_weth else "historical state, untouched"
        lines = [
            f"[fork {kind}] Base fork @ block {self.fork_block} via {self.rpc}; tracked {self.pools_tracked} pools"
        ]
        if self.dump_weth:
            lines.append(
                f"  whale dumped {self.dump_weth / 1e18:.0f} WETH on Aerodrome WETH/USDC for {self.dump_usdc_out / 1e6:,.0f} USDC"
            )
        by_opp = {o["id"]: o for o in self.opportunities}
        for e in self.executions:
            o = by_opp[e["opportunity_id"]]
            d = int(e["borrow_decimals"])
            lines.append(
                f"  {e['status'].upper():8} route: {o['route']}\n"
                f"           size {int(e['amount']) / 10**d:,.6f} {e['borrow_symbol']} | predicted {int(e['predicted_profit']) / 10**d:,.6f} | "
                f"simulated {int(o['simulated_profit'] or 0) / 10**d:,.6f} | realized {int(e['realized_profit'] or 0) / 10**d:,.6f} "
                f"{e['borrow_symbol']} | gas {e['gas_used']} | net ${e['realized_net_usd'] or 0:,.2f} | tx {e['tx_hash']}"
            )
        lines.append(
            f"  bot token deltas: { {k: v for k, v in self.bot_deltas.items() if v} }  ({self.duration_s:.0f}s)"
        )
        return lines


def _follow(node: Anvil, engine: Engine, blocks: int, max_errors: int = 4) -> None:
    """Hand the engine ``blocks`` new blocks the way Engine.run does: an RPC error (on a fork, usually the
    upstream RPC timing out while anvil fills its cache) is logged and the next block retries the work."""
    errors = 0
    while blocks:
        b = node.mine()
        try:
            engine.on_block(b)
            blocks -= 1
        except (Web3RPCError, requests.RequestException) as exc:
            errors += 1
            if errors > max_errors:
                raise
            log.warning("fork: block %d failed (%s); retrying on the next block", b, str(exc)[:120])


def run_induced_arb(
    rpc: str,
    fork_block: int,
    db_path: Path | None = None,
    dump_weth: float = 3,
    only_tokens: tuple[str, ...] | None = None,
) -> ForkResult:
    """``dump_weth`` = 3 moves the (thin, ~122 WETH) Aerodrome WETH/USDC volatile pool ~5% at the pinned block.
    With ``dump_weth`` = 0 the market is left exactly as it was at the end of ``fork_block``.

    ``only_tokens`` limits the bot to those symbols. On a fork every storage slot is fetched from the upstream
    RPC one request at a time, so a whole-market evaluation at a block nobody cached takes many minutes."""
    t0 = time.time()
    db_path = db_path or Path(tempfile.mkdtemp(prefix="arbbot-fork-")) / "arbbot.sqlite"
    with Anvil(fork_url=rpc, fork_block=fork_block, startup_timeout_s=180) as node:
        w3 = node.w3
        reg = load_registry("base")
        if only_tokens:
            reg = dataclasses.replace(
                reg, tokens=TokenRegistry(t for t in reg.tokens if t.symbol in only_tokens)
            )
        accounts = list(w3.eth.accounts)
        bot, whale = checksum(accounts[1]), checksum(accounts[2])
        executor = deploy_executor(node, reg.flash_lender, bot)
        reg = dataclasses.replace(reg, executor=executor)

        dump, usdc_out = int(dump_weth * 10**18), 0
        if dump:
            wrap_weth(node, reg, whale, dump)
            usdc_out = aerodrome_swap(node, reg, whale, reg.weth, reg.usd_token, dump)

        tokens = {t.symbol: t.address for t in reg.tokens}
        erc = {s: w3.eth.contract(address=checksum(a), abi=abis.ERC20) for s, a in tokens.items()}
        before = {s: int(c.functions.balanceOf(bot).call()) for s, c in erc.items()}

        settings = load_settings(mode="fork", network="base", rpc_url=node.url, db_path=db_path)
        chain = Chain(node.url, reg.multicall3, timeout=300)
        store = Store(db_path)
        sender = Sender(chain, settings, DEV_KEYS[1])
        engine = Engine(EngineContext(settings, reg, chain, store, sender, executor))

        node.set_automine(False)
        _follow(node, engine, blocks=2)
        b = node.mine()  # mine whatever the engine sent last, then reconcile without evaluating new trades
        engine.reconcile(b)
        node.set_automine(True)
        assert not store.pending_executions(), "unreconciled transactions"

        after = {s: int(c.functions.balanceOf(bot).call()) for s, c in erc.items()}
        res = ForkResult(
            fork_block=fork_block,
            rpc=rpc,
            dump_weth=dump,
            dump_usdc_out=usdc_out,
            opportunities=store.opportunities(limit=100_000),
            executions=store.executions(limit=100_000),
            bot_deltas={s: after[s] - before[s] for s in tokens},
            pools_tracked=len(engine.pools),
            duration_s=time.time() - t0,
        )
        store.close()
        return res
