"""Declarative scenarios (``sim/scenarios/*.yaml``) and the runner that plays them against the REAL engine.

A run: fresh anvil -> deploy market -> seed pools -> pre-fund actors -> switch to manual mining ->
for each tick: submit 'before' actions, mine one block, let the engine process it, submit 'after_engine'
actions (they land in the NEXT block, ahead of the bot when they pay a higher priority fee) -> mine a final
block and reconcile. Everything the bot decided is read back from its own SQLite store; everything that
actually happened is read back from the chain.
"""

from __future__ import annotations

import json
import logging
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from web3 import Web3

from arbbot import abis
from arbbot.abis import forge_artifact
from arbbot.chain import Chain, checksum
from arbbot.config import load_settings
from arbbot.engine import Engine, EngineContext
from arbbot.execution.sender import Sender
from arbbot.registry import load_registry
from arbbot.store import Store
from sim.anvil import Anvil
from sim.deploy import SimEnv, deploy_environment, deploy_extra_token
from sim.oracle import Oracle, Window

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"
log = logging.getLogger("arbbot.sim")


@dataclass
class ScenarioSpec:
    name: str
    description: str
    ticks: int
    pools: list[dict[str, Any]]
    actions: list[dict[str, Any]] = field(default_factory=list)
    expect: dict[str, Any] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    extra_tokens: list[dict[str, Any]] = field(default_factory=list)
    executor_idle: dict[str, float] = field(default_factory=dict)
    base_fee_wei: int = 100_000_000  # 0.1 gwei, pinned every block
    premium_bps: int = 5

    @classmethod
    def load(cls, path_or_name: str | Path) -> ScenarioSpec:
        p = Path(path_or_name)
        if not p.exists():
            p = SCENARIO_DIR / f"{path_or_name}.yaml"
        raw = yaml.safe_load(p.read_text())
        return cls(**raw)


def all_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml"))


@dataclass
class ScenarioResult:
    spec: ScenarioSpec
    opportunities: list[dict[str, Any]]
    executions: list[dict[str, Any]]
    pools: list[dict[str, Any]]
    token_symbols: dict[str, str]  # address(lower) -> symbol
    token_decimals: dict[str, int]  # symbol -> decimals
    bot_deltas: dict[str, int]  # symbol -> on-chain balance change of the bot (owner) account
    bot_eth_spent_wei: int
    bot_txs_sent: int
    executor_before: dict[str, int]
    executor_after: dict[str, int]
    attacks: list[dict[str, Any]]
    extra_tokens: dict[str, str]
    db_path: Path
    registry: dict[str, Any]
    engine_blocks: list[int]  # blocks the runner handed to the engine, in order
    windows: list[Window]  # profitable windows that existed at those blocks, per the independent oracle
    duration_s: float

    @property
    def executed(self) -> list[dict[str, Any]]:
        return [e for e in self.executions if e["status"] == "success"]

    @property
    def reverted(self) -> list[dict[str, Any]]:
        return [e for e in self.executions if e["status"] == "reverted"]

    def summary_lines(self) -> list[str]:
        lines = [f"[{self.spec.name}] {self.spec.description.strip().splitlines()[0]}"]
        by_opp = {o["id"]: o for o in self.opportunities}
        for e in sorted(self.executions, key=lambda x: x["id"]):
            o = by_opp.get(e["opportunity_id"], {})
            d = int(e["borrow_decimals"])
            sym = e["borrow_symbol"]

            def fmt(v: Any, d: int = d) -> str:
                return "-" if v is None else f"{int(v) / 10**d:.6f}"

            lines.append(
                f"  {e['status'].upper():8} detected@block {o.get('block')}  route: {o.get('route')}\n"
                f"           size {fmt(e['amount'])} {sym} | predicted {fmt(e['predicted_profit'])} | "
                f"simulated {fmt(o.get('simulated_profit'))} | realized {fmt(e['realized_profit'])} {sym} | "
                f"gas {e['gas_used']} | net ${(e['realized_net_usd'] or 0):.2f} | tx {e['tx_hash']}"
                + (f"\n           error: {e['error']}" if e.get("error") else "")
                + (
                    f"\n           note: {len(e['interfered_by'])} earlier tx(s) in the same block moved these pools first"
                    if e.get("interfered_by")
                    else ""
                )
            )
        reasons: dict[str, int] = {}
        for o in self.opportunities:
            if o["status"] == "rejected":
                reasons[o["reason"]] = reasons.get(o["reason"], 0) + 1
        lines.append(f"  opportunities: {len(self.opportunities)}  rejected by reason: {reasons or '{}'}")
        lines.append(
            f"  bot token deltas: { {k: v for k, v in self.bot_deltas.items() if v} or '{}' }  "
            f"bot txs: {self.bot_txs_sent}  gas spent: {self.bot_eth_spent_wei / 1e18:.8f} ETH"
        )
        for a in self.attacks:
            lines.append(
                f"  attack {a['kind']}: {'REVERTED' if not a['success'] else 'SUCCEEDED'} ({a.get('reason')})"
            )
        return lines


# ---------------------------------------------------------------------------------------------- runner
def _seed(env: SimEnv, pools: list[dict[str, Any]]) -> None:
    for p in pools:
        a, b = p["pair"]
        if env.dexes[p["dex"]]["kind"] == "uniswap_v2":
            env.add_v2_liquidity(p["dex"], a, b, p["amounts"][0], p["amounts"][1])
        else:
            env.create_v3_pool(p["dex"], a, b, p["fee"], p["price"])
            for pos in p["positions"]:
                env.mint_v3(
                    p["dex"], a, b, p["fee"], pos["amounts"][0], pos["amounts"][1], pos.get("range_pct")
                )


def _prepare_attacks(env: SimEnv, actions: list[dict[str, Any]]) -> dict[str, Any]:
    ctx: dict[str, Any] = {}
    if any(a.get("type") == "attack" and a["kind"] == "foreign_flashloan" for a in actions):
        art = forge_artifact("FlashLoanHijacker", "Malicious")
        h = (
            env.w3.eth.contract(abi=art["abi"], bytecode=art["bytecode"]["object"])
            .constructor()
            .transact({"from": env.roles["attacker"]})
        )
        ctx["hijacker"] = env.w3.eth.wait_for_transaction_receipt(h)["contractAddress"]
        ctx["hijacker_abi"] = art["abi"]
    env.node.set_balance(env.roles["attacker"], 10**22)
    return ctx


def _send_attack(env: SimEnv, act: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    attacker = env.roles["attacker"]
    ex = env.w3.eth.contract(address=checksum(env.executor), abi=abis.executor_abi())
    params = {"from": attacker, "gas": 2_000_000}
    asset, other = env.token(act.get("asset", "USDC")), env.token(act.get("other", "WETH"))
    amount = env.units(act.get("asset", "USDC"), act.get("amount", 20_000))
    kind = act["kind"]
    if kind == "foreign_flashloan":
        hj = env.w3.eth.contract(address=ctx["hijacker"], abi=ctx["hijacker_abi"])
        fn = hj.functions.attack(env.lender, env.executor, asset, other, amount)
    elif kind == "direct_execute":
        router = env.dexes["SushiV2"]["router"]
        steps = [
            (0, router, asset, other, 0, False, "0x" + "00" * 20, 0),
            (0, router, other, asset, 0, False, "0x" + "00" * 20, 0),
        ]
        fn = ex.functions.execute(asset, amount, steps, 0)
    elif kind == "direct_callback":
        fn = ex.functions.executeOperation(asset, amount, 0, env.executor, b"")
    else:
        raise ValueError(kind)
    try:
        fn.call({"from": attacker})
        reason = "call did not revert"
    except Exception as exc:
        from arbbot.execution.simulator import decode_revert

        data = getattr(exc, "data", None)
        reason = decode_revert(data) if data else str(exc)[:120]
    h = fn.transact(params)
    return {"kind": kind, "tx": "0x" + bytes(h).hex(), "reason": reason}


def run_scenario(spec: ScenarioSpec | str, db_path: Path | None = None) -> ScenarioResult:
    if isinstance(spec, str):
        spec = ScenarioSpec.load(spec)
    t0 = time.time()
    db_path = db_path or Path(tempfile.mkdtemp(prefix=f"arbbot-{spec.name}-")) / "arbbot.sqlite"
    with Anvil(base_fee_wei=spec.base_fee_wei) as node:
        # The deploy writes the local address book in registry/base.json's format, and the bot loads it
        # through the same loader it uses for Base.
        registry_path = db_path.parent / "registry-local.json"
        env = deploy_environment(node, premium_bps=spec.premium_bps, registry_out=registry_path)
        for t in spec.extra_tokens:
            deploy_extra_token(env, t["id"], t["name"], t["symbol"], t["decimals"])
        _seed(env, spec.pools)
        for sym, amt in spec.executor_idle.items():
            env.fund(sym, env.executor, env.units(sym, amt))
        for act in spec.actions:
            if act.get("type", "swap") == "swap":
                env.prepare_swap(act["dex"], act["token_in"], act["amount"], act.get("actor", "whale"))
        attack_ctx = _prepare_attacks(env, spec.actions)
        oracle = Oracle(env, spec.pools)
        engine_blocks: list[int] = []

        bot = env.roles["bot"]
        allow = {sym: addr for sym, addr in env.tokens.items()}
        bot_before = {sym: env.balance(addr, bot) for sym, addr in allow.items()}
        bot_eth_before = env.w3.eth.get_balance(bot)
        nonce_before = env.w3.eth.get_transaction_count(bot)
        exec_before = {sym: env.balance(addr, env.executor) for sym, addr in allow.items()}

        reg = load_registry("local", registry_path)
        settings = load_settings(
            mode="scenario", network="local", rpc_url=node.url, db_path=db_path, **spec.settings
        )
        chain = Chain(node.url, reg.multicall3)
        store = Store(db_path)
        sender = Sender(chain, settings, env.keys["bot"])
        engine = Engine(
            EngineContext(settings, reg, chain, store, sender, reg.executor, discovery_from_block=0)
        )

        node.set_automine(False)
        attacks: list[dict[str, Any]] = []
        for tick in range(spec.ticks):
            for act in (
                a for a in spec.actions if a["tick"] == tick and a.get("phase", "before") == "before"
            ):
                attacks += _run_action(env, act, attack_ctx)
            block = node.mine()
            engine.on_block(block)
            engine_blocks.append(block)
            for act in (a for a in spec.actions if a["tick"] == tick and a.get("phase") == "after_engine"):
                attacks += _run_action(env, act, attack_ctx)
        block = node.mine()
        engine.on_block(block)
        engine_blocks.append(block)
        node.mine()  # include anything sent in the last step, then settle it
        engine.reconcile(env.w3.eth.block_number)
        windows = [w for b in engine_blocks for w in oracle.windows(b)]
        node.set_automine(True)

        for a in attacks:
            rcpt = env.w3.eth.get_transaction_receipt(a["tx"])
            a["success"] = rcpt["status"] == 1
        executions = store.executions(limit=100_000)
        opps = {o["id"]: o for o in store.opportunities(limit=100_000)}
        for e in executions:
            e["interfered_by"] = _interference(
                env, e["tx_hash"], json.loads(opps[e["opportunity_id"]]["pools"])
            )
        bot_after = {sym: env.balance(addr, bot) for sym, addr in allow.items()}
        exec_after = {sym: env.balance(addr, env.executor) for sym, addr in allow.items()}
        result = ScenarioResult(
            spec=spec,
            opportunities=store.opportunities(limit=100_000),
            executions=executions,
            pools=store.pools(),
            token_symbols={addr.lower(): sym for sym, addr in allow.items()},
            token_decimals={sym: env.decimals[addr.lower()] for sym, addr in allow.items()},
            bot_deltas={sym: bot_after[sym] - bot_before[sym] for sym in allow},
            bot_eth_spent_wei=bot_eth_before - env.w3.eth.get_balance(bot),
            bot_txs_sent=env.w3.eth.get_transaction_count(bot) - nonce_before,
            executor_before=exec_before,
            executor_after=exec_after,
            attacks=attacks,
            extra_tokens=dict(env.extra_tokens),
            db_path=db_path,
            registry=env.registry,
            engine_blocks=engine_blocks,
            windows=windows,
            duration_s=time.time() - t0,
        )
        store.close()
        return result


def _interference(env: SimEnv, tx_hash: str, pools: list[str]) -> list[str]:
    """Hashes of transactions mined earlier in the same block that touched any pool on the bot's route."""
    rcpt = env.w3.eth.get_transaction_receipt(tx_hash)  # type: ignore[arg-type]
    block = env.w3.eth.get_block(rcpt["blockNumber"])
    watched = {p.lower() for p in pools}
    hits = []
    for h in block["transactions"][: rcpt["transactionIndex"]]:
        assert isinstance(h, bytes)  # block fetched without full transactions: hashes only
        other = env.w3.eth.get_transaction_receipt(h)
        if any(lg["address"].lower() in watched for lg in other["logs"]):
            hits.append("0x" + bytes(h).hex())
    return hits


def _run_action(env: SimEnv, act: dict[str, Any], attack_ctx: dict[str, Any]) -> list[dict[str, Any]]:
    kind = act.get("type", "swap")
    if kind == "swap":
        env.send_swap(
            act["dex"],
            act["token_in"],
            act["token_out"],
            act["amount"],
            act.get("actor", "whale"),
            act.get("fee"),
            Web3.to_wei(act.get("priority_fee_gwei", 0.001), "gwei"),
        )
        return []
    if kind == "attack":
        return [_send_attack(env, act, attack_ctx)]
    raise ValueError(f"unknown action type {kind}")
