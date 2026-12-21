"""The arbitrage engine. One code path for every mode (hermetic scenario, Base fork, paper, live).

Per block:
  1. reconcile receipts of transactions we sent earlier (realised PnL)
  2. find pools touched since the last block (Sync/Swap/Mint/Burn logs) and newly created pools
  3. refresh pool state with one Multicall3 call
  4. for every cycle on a touched pair: marginal-edge filter -> size -> cost -> simulate -> send / record
Every evaluated cycle with a price gap is written to the store with an outcome and a machine-readable reason.
"""

from __future__ import annotations

import itertools
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from web3.exceptions import TransactionNotFound
from web3.logs import DISCARD

from arbbot import abis
from arbbot import store as S
from arbbot.abis import executor_abi
from arbbot.chain import Chain, checksum, redact_url
from arbbot.config import Settings
from arbbot.dexes import DexAdapter, Pool, make_adapter
from arbbot.execution.builder import build_execute
from arbbot.execution.sender import Sender, SendGuardError, SendRejected, TradeCapError
from arbbot.execution.simulator import SimResult, decode_revert, simulate_execute, simulate_with_override
from arbbot.registry import Registry
from arbbot.store import Store, WrongChainDatabase
from arbbot.strategy.costs import GasCost, PriceBook, l1_fee_wei, net_profit
from arbbot.strategy.cycles import Cycle, enumerate_cycles, group_by_pair, marginal_edge
from arbbot.strategy.sizing import Quoter, SizedTrade, optimise_sizes

log = logging.getLogger("arbbot.engine")

#: Fixed gas of the flash-loan wrapper (Aave flashLoanSimple + our checks), for the pre-send estimate only.
FLASH_OVERHEAD_GAS = 110_000


@dataclass
class EngineContext:
    settings: Settings
    registry: Registry
    chain: Chain
    store: Store
    sender: Sender | None = None  # None => never signs (paper mode)
    executor: str | None = None  # deployed ArbExecutor (required to send)
    #: paper mode: owner address used for state-override simulation
    sim_owner: str = "0x000000000000000000000000000000000000dEaD"
    discovery_from_block: int | None = None  # scan factory creation logs from here (None = latest only)
    #: Record cycles whose fee-less mid-price gap is at least this many bps even if fees eat the edge.
    record_min_gap_bps: float = 10.0


@dataclass
class Candidate:
    cycle: Cycle
    trade: SizedTrade
    gas_units: int
    gas_tok: int
    min_extra: int
    expected_net_usd: float
    base: dict[str, Any]


class Engine:
    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx
        self.settings = ctx.settings
        self.registry = ctx.registry
        self.chain = ctx.chain
        self.store = ctx.store
        self.adapters: dict[str, DexAdapter] = {
            d.name: make_adapter(d, ctx.chain) for d in ctx.registry.dexes
        }
        self._by_factory = {a.cfg.factory.lower(): a for a in self.adapters.values()}
        self.pools: dict[str, Pool] = {}
        self.ignored_pools: dict[str, str] = {}
        self.quoter = Quoter(ctx.chain, self.adapters)
        self.premium_bps = 0
        self.last_block: int | None = None
        self.in_flight: dict[str, set[str]] = {}  # tx hash -> pool keys
        self._dirty: set[tuple[str, str]] = set()  # pairs that still need a (re-)evaluation
        self._seen_logs: dict[tuple[str, int], int] = {}  # (tx, log index) -> block, over the overlap window
        self._logs_from = 0  # older events are already part of the state every pool was evaluated with
        self._market_block = 0  # block of the last discovery
        self.executor_contract = ctx.chain.w3.eth.contract(
            address=checksum(ctx.executor or "0x0000000000000000000000000000000000000001"), abi=executor_abi()
        )
        self.blocks_processed = 0  # head updates handled (each covers every block since the previous one)
        self.blocks_covered = 0
        self._quiet: dict[str, tuple[str, object]] = {}  # cycle id -> last unsized rejection recorded
        self.l1_oracle: str | None = None  # GasPriceOracle predeploy, if the chain has one
        self._fee_block: int | None = None
        self._base_fee = 0
        self._l1_fees: dict[bytes, int] = {}

    # ================================================================ bootstrap / discovery
    def bootstrap(self, block: int) -> None:
        reg = self.registry
        self.store.claim_chain(
            f"{reg.network}:{self.ctx.sender.sign_chain_id if self.ctx.sender else 'read-only'}"
        )
        oracle = reg.gas_price_oracle
        self.l1_oracle = oracle if oracle and self.chain.has_code(oracle, block) else None
        self._load_market(block)
        for (
            ex
        ) in self.store.pending_executions():  # sent by an earlier run and not settled: pools still taken
            self.in_flight[ex["tx_hash"]] = {a.lower() for a in json.loads(ex["pools"] or "[]")}
        if self.ctx.discovery_from_block is not None and self.ctx.discovery_from_block <= block:
            self._scan_creations(self.ctx.discovery_from_block, block)
        self._refresh(list(self.pools.values()), block)
        self.store.set_status(
            mode=self.settings.mode,
            network=reg.network,
            chain_id=self.chain.chain_id,
            rpc=redact_url(self.chain.rpc_url),
            pools_ignored=len(self.ignored_pools),
            executor=self.ctx.executor,
            signer=self.ctx.sender.address if self.ctx.sender else None,
            started_at=time.time(),
            config=self.settings.public_view(),
        )
        log.info(
            "bootstrap: %d pools tracked, %d ignored, premium %d bps",
            len(self.pools),
            len(self.ignored_pools),
            self.premium_bps,
        )

    def _load_market(self, block: int) -> None:
        """What changes rarely: the flash premium, which pools exist, and their fees."""
        premium = self.chain.call(
            self.registry.flash_lender, abis.AAVE_POOL, "FLASHLOAN_PREMIUM_TOTAL", block=block
        )
        self.premium_bps = int(premium)
        self._discover_allowlisted(block)
        self._market_block = block
        self.store.set_status(flash_premium_bps=self.premium_bps, pools_tracked=len(self.pools))

    def _discover_allowlisted(self, block: int) -> None:
        tokens = list(self.registry.tokens)
        calls, metas = [], []
        for a, b in itertools.combinations(tokens, 2):
            for adapter in self.adapters.values():
                for call, meta in adapter.discovery_calls(a.address, b.address):
                    calls.append(call)
                    metas.append((adapter, a, b, meta))
        results = self.chain.multicall(calls, block=block)
        new: list[Pool] = []
        for (adapter, a, b, meta), (ok, addr) in zip(metas, results, strict=True):
            if not ok or int(addr, 16) == 0:
                continue
            t0, t1 = sorted([a.address, b.address], key=str.lower)
            new.append(self._track(adapter, addr, t0, t1, meta))
        self._resolve_fees(new, block)

    def _track(
        self, adapter: DexAdapter, address: str, token0: str, token1: str, meta: dict[str, Any]
    ) -> Pool:
        pool = adapter.make_pool(address, token0, token1, meta)
        tok0, tok1 = self.registry.tokens.require(token0), self.registry.tokens.require(token1)
        pool.decimals0, pool.decimals1 = tok0.decimals, tok1.decimals
        self.pools[pool.key] = pool
        self.store.upsert_pool(pool, tracked=True)
        return pool

    def _resolve_fees(self, pools: list[Pool], block: int) -> None:
        calls, owners = [], []
        for p in pools:
            for c in self.adapters[p.dex].fee_calls(p):
                calls.append(c)
                owners.append(p)
        if not calls:
            return
        for p, res in zip(owners, self.chain.multicall(calls, block=block), strict=True):
            self.adapters[p.dex].apply_fee(p, [res])
            self.store.upsert_pool(p, tracked=True)

    def _scan_creations(self, from_block: int, to_block: int) -> None:
        """Pick up pools created by known factories; only allowlisted tokens (by address) are tracked."""
        step = self.settings.max_log_range
        while to_block - from_block + 1 > step:
            self._scan_creations(from_block, from_block + step - 1)
            from_block += step
        topics = [a.creation_event_topic() for a in self.adapters.values() if a.creation_event_topic()]
        logs = self.chain.w3.eth.get_logs(
            {
                "fromBlock": from_block,
                "toBlock": to_block,
                "address": [checksum(a.cfg.factory) for a in self.adapters.values()],
                "topics": [topics],
            }
        )
        decoded_logs = []
        for lg in logs:
            adapter = self._by_factory.get(lg["address"].lower())
            if (
                adapter is None
                or "0x" + lg["topics"][0].hex().removeprefix("0x") != adapter.creation_event_topic()
            ):
                continue
            decoded = adapter.decode_creation_log(dict(lg))
            if (
                decoded is None
                or decoded[0].lower() in self.pools
                or decoded[0].lower() in self.ignored_pools
            ):
                continue
            decoded_logs.append((adapter, decoded))
        symbols = self._symbols({t for _, d in decoded_logs for t in (d[1], d[2])}, to_block)
        new: list[Pool] = []
        for adapter, (pool_addr, t0, t1, meta) in decoded_logs:
            tok0 = self.registry.tokens.identify(t0, symbols.get(t0.lower()))
            tok1 = self.registry.tokens.identify(t1, symbols.get(t1.lower()))
            if tok0 is None or tok1 is None:
                unknown = [
                    f"{t} (symbol {symbols.get(t.lower())!r})"
                    for t, tok in ((t0, tok0), (t1, tok1))
                    if tok is None
                ]
                note = f"ignored: token(s) not allowlisted by address: {', '.join(unknown)}"
                self.ignored_pools[pool_addr.lower()] = note
                self.store.upsert_pool(adapter.make_pool(pool_addr, t0, t1, meta), tracked=False, note=note)
                log.info("pool %s %s", pool_addr, note)
                continue
            new.append(self._track(adapter, pool_addr, tok0.address, tok1.address, meta))
        self._resolve_fees(new, to_block)

    def _symbols(self, addresses: set[str], block: int) -> dict[str, str]:
        """Self-reported symbol() of each token (for logs only)."""
        addrs = sorted(addresses)
        res = self.chain.multicall(
            [self.chain.make_call(a, abis.ERC20, "symbol") for a in addrs], block=block
        )
        return {a.lower(): (v if ok else "?") for a, (ok, v) in zip(addrs, res, strict=True)}

    # ================================================================ state
    def _refresh(self, pools: list[Pool], block: int) -> None:
        calls, owners = [], []
        for p in pools:
            cs = self.adapters[p.dex].state_calls(p)
            calls.extend(cs)
            owners.append((p, len(cs)))
        results = self.chain.multicall(calls, block=block)
        i = 0
        for p, n in owners:
            self.adapters[p.dex].apply_state(p, results[i : i + n], block)
            i += n

    def _touched(self, from_block: int, to_block: int) -> set[str]:
        if not self.pools:
            return set()
        # Never before our own first block: on a fork that would send every query to the upstream RPC.
        overlap_from = max(self._logs_from, from_block - self.settings.log_overlap_blocks)
        if to_block - overlap_from + 1 > self.settings.max_log_range:
            self._seen_logs.clear()
            self._logs_from = to_block + 1
            return set(self.pools)  # after a stall: state is re-read anyway, so skip the log query
        topics = sorted({t for a in self.adapters.values() for t in a.change_topics()})
        logs = self.chain.w3.eth.get_logs(
            {
                "fromBlock": overlap_from,
                "toBlock": to_block,
                "address": [checksum(p.address) for p in self.pools.values()],
                "topics": [topics],
            }
        )
        touched = set()
        for lg in logs:
            key = (bytes(lg["transactionHash"]).hex(), int(lg["logIndex"]))
            if key not in self._seen_logs:  # new, or left out of an earlier answer
                touched.add(lg["address"].lower())
            self._seen_logs[key] = int(lg["blockNumber"])
        self._seen_logs = {
            k: b for k, b in self._seen_logs.items() if b >= to_block - 2 * self.settings.log_overlap_blocks
        }
        return touched

    # ================================================================ main step
    def on_block(self, block: int) -> None:
        if self.last_block is not None and block <= self.last_block:
            return
        if self.last_block is None:
            self._logs_from = block + 1
            self.bootstrap(block)  # first: receipts left pending by an earlier run need pool prices
            self.reconcile(block)
            touched = set(self.pools)
        else:
            self.reconcile(block)
            if self.ctx.discovery_from_block is not None:
                self._scan_creations(self.last_block + 1, block)
            touched = self._touched(self.last_block + 1, block)
            if block - self._market_block >= self.settings.rediscover_blocks:
                self._load_market(block)
                touched = set(self.pools)
            if touched or self._dirty:
                self._refresh(list(self.pools.values()), block)
        self.blocks_covered += 1 if self.last_block is None else block - self.last_block
        self.last_block = block
        self.blocks_processed += 1
        self._dirty |= {self.pools[k].pair_key for k in touched if k in self.pools}
        if self._dirty:
            pairs, self._dirty = self._dirty, set()
            try:
                self.evaluate(pairs, block)  # may itself put pairs back that deserve another look
            except Exception:
                self._dirty |= pairs  # an RPC error must not lose the opportunity
                raise
        self.store.set_status(
            last_block=block,
            last_update=time.time(),
            blocks_processed=self.blocks_processed,
            rpc_ok=True,
            pools_tracked=len(self.pools),
        )

    def run(self, duration_s: float | None = None, max_blocks: int | None = None) -> None:
        """Follow the chain head until ``duration_s`` elapses or ``max_blocks`` blocks were processed."""
        start = time.time()
        while True:
            try:
                bn = self.chain.block_number()
                if self.last_block is None or bn > self.last_block:
                    self.on_block(bn)
            except (SendGuardError, WrongChainDatabase):
                raise
            except Exception as exc:  # keep following the chain through transient RPC errors
                err = self.chain.scrub(exc)[:300]
                log.warning("block loop error: %s", err)
                self.store.set_status(rpc_ok=False, last_error=err, last_update=time.time())
            if duration_s is not None and time.time() - start >= duration_s:
                return
            if max_blocks is not None and self.blocks_processed >= max_blocks:
                return
            time.sleep(self.settings.poll_interval_s)

    # ================================================================ evaluation
    def evaluate(self, pairs: set[tuple[str, str]], block: int) -> None:
        """Assess every cycle on the touched pairs, then execute the best ones first (one trade per pool)."""
        live_pools = [p for p in self.pools.values() if self.adapters[p.dex].has_liquidity(p)]
        by_pair = group_by_pair(live_pools)
        book = PriceBook(live_pools, self.registry.weth_token, self.registry.usd)
        sizeable = [
            (cycle, base)
            for cycle in enumerate_cycles(by_pair, self.registry.tokens, only_pairs=pairs)
            if (base := self._prefilter(cycle, book, block)) is not None
        ]
        jobs = []
        for cycle, base in sizeable:
            lo, hi = self._size_bounds(cycle, book)
            base["size_bounds"] = (lo, hi)
            jobs.append((cycle, lo, hi))
        trades = optimise_sizes(jobs, self.quoter, self.premium_bps, block=block)  # one batch for all
        candidates = [
            c
            for (cycle, base), trade in zip(sizeable, trades, strict=True)
            if (c := self._cost(cycle, base, trade, block, book)) is not None
        ]
        candidates.sort(key=lambda c: c.expected_net_usd, reverse=True)
        busy = set().union(*self.in_flight.values()) if self.in_flight else set()
        for cand in candidates:
            pools = {cand.cycle.buy.key, cand.cycle.sell.key}
            if pools & busy:
                self.store.add_opportunity(
                    **cand.base,
                    status=S.REJECTED,
                    reason=S.IN_FLIGHT,
                    detail="a pool on this route is already used by a better trade in flight",
                )
                continue
            if self._execute(cand, block, book):
                busy |= pools

    def _gap_bps(self, cycle: Cycle) -> float:
        r1 = self.adapters[cycle.buy.dex].marginal_rate(cycle.buy, cycle.borrow.address) / (
            1 - cycle.buy.fee_fraction
        )
        r2 = self.adapters[cycle.sell.dex].marginal_rate(cycle.sell, cycle.mid.address) / (
            1 - cycle.sell.fee_fraction
        )
        return (r1 * r2 - 1) * 10_000

    def _size_bounds(self, cycle: Cycle, book: PriceBook) -> tuple[int, int]:
        lo = book.usd_to_token(self.settings.min_borrow_usd, cycle.borrow) or 1
        return lo, book.usd_to_token(self.settings.borrow_cap_usd, cycle.borrow) or lo

    def _prefilter(self, cycle: Cycle, book: PriceBook, block: int) -> dict[str, Any] | None:
        """Checks that need no quote. Records a rejection, or returns the opportunity's base row."""
        s = self.settings
        gap_bps = self._gap_bps(cycle)
        edge = marginal_edge(cycle, self.adapters, self.premium_bps)
        if edge <= 0 and gap_bps < self.ctx.record_min_gap_bps:
            return None  # pools agree on price; nothing worth recording

        base: dict[str, Any] = {
            "block": block,
            "cycle_id": cycle.id,
            "pair": cycle.pair_label,
            "route": cycle.label,
            "pools": [cycle.buy.address, cycle.sell.address],
            "borrow_token": cycle.borrow.address,
            "borrow_symbol": cycle.borrow.symbol,
            "borrow_decimals": cycle.borrow.decimals,
            "edge_bps": edge * 10_000,
        }
        if edge <= 0:
            self._reject_quiet(
                base,
                S.NO_EDGE,
                round(gap_bps),
                f"price gap {gap_bps:.1f} bps does not cover pool fees + {self.premium_bps} bps flash premium",
            )
            return None

        # ---- liquidity floor
        for p in (cycle.buy, cycle.sell):
            usd = book.to_usd(p.reserve_of(cycle.borrow.address), cycle.borrow)
            if usd is None:
                self._reject_quiet(base, S.NO_PRICE, None, f"no USD price for {cycle.borrow.symbol}")
                return None
            if usd < s.min_pool_liquidity_usd:
                self._reject_quiet(
                    base,
                    S.LIQUIDITY_TOO_LOW,
                    (p.key, round(usd, -2)),
                    f"{p.label} holds ${usd:,.0f} of {cycle.borrow.symbol} < ${s.min_pool_liquidity_usd:,.0f}",
                )
                return None
        self._quiet.pop(cycle.id, None)
        return base

    def _cost(
        self, cycle: Cycle, base: dict[str, Any], trade: SizedTrade, block: int, book: PriceBook
    ) -> Candidate | None:
        """Cost a sized trade. Records a rejection, or returns a Candidate."""
        s = self.settings
        lo, hi = base.pop("size_bounds")
        base.update(amount=trade.amount, gross_profit=trade.gross_profit, premium=trade.premium)
        if trade.gross_profit <= 0:
            d = cycle.borrow.decimals
            self.store.add_opportunity(
                **base,
                status=S.REJECTED,
                reason=S.BELOW_MIN_PROFIT,
                detail=(
                    f"no size from {lo / 10**d:.6g} to {hi / 10**d:.6g} {cycle.borrow.symbol} is profitable "
                    "after price impact, pool fees and flash premium"
                ),
            )
            return None

        # ---- costs (pre-simulation estimate)
        min_extra = book.usd_to_token(s.min_profit_usd, cycle.borrow) or 0
        gas_units = (
            FLASH_OVERHEAD_GAS
            + self.adapters[cycle.buy.dex].step_gas
            + self.adapters[cycle.sell.dex].step_gas
        )
        cost = self._gas_cost(gas_units, block, b"\x00" * 900)
        gas_tok = book.wei_to_token(cost.total_wei, cycle.borrow)
        if gas_tok is None:
            self.store.add_opportunity(
                **base, status=S.REJECTED, reason=S.NO_PRICE, detail="cannot price gas in borrow token"
            )
            return None
        if net_profit(trade.gross_profit, gas_tok) < min_extra:
            self._reject_cost(base, trade, gas_tok, min_extra, cycle, book, "estimate")
            return None
        net_usd = book.to_usd(net_profit(trade.gross_profit, gas_tok), cycle.borrow) or 0.0
        return Candidate(cycle, trade, gas_units, gas_tok, min_extra, net_usd, base)

    def _execute(self, cand: Candidate, block: int, book: PriceBook) -> bool:
        """Simulate a candidate and send it (or record why not). Returns True if its pools are now taken: a
        transaction was sent, or paper mode would have sent one."""
        s = self.settings
        cycle, trade, base = cand.cycle, cand.trade, cand.base
        gas_tok, min_extra = cand.gas_tok, cand.min_extra
        min_profit = gas_tok + min_extra
        built = build_execute(
            self.executor_contract, cycle, self.adapters, trade, min_profit, s.step_slippage_bps
        )
        sim = self._simulate(built.calldata, block)
        if not sim.ok:
            self.store.add_opportunity(
                **base,
                gas_cost_token=gas_tok,
                predicted_net=trade.gross_profit - gas_tok,
                predicted_net_usd=book.to_usd(trade.gross_profit - gas_tok, cycle.borrow),
                min_profit=min_profit,
                status=S.REJECTED,
                reason=S.SIM_REVERTED if sim.reverted else S.SIM_UNAVAILABLE,
                detail=self.chain.scrub(sim.error),
            )
            if not sim.reverted:
                self._dirty.add(cycle.buy.pair_key)  # nobody answered: ask again on the next block
            return False

        # What the chain says now beats a quote that may be a few blocks old.
        gross = trade.gross_profit if sim.profit is None else min(sim.profit, trade.gross_profit)
        # Refine with the simulated gas and the L1 fee of the real calldata.
        cost = self._gas_cost(sim.gas or cand.gas_units, block, built.calldata)
        gas_tok = book.wei_to_token(cost.total_wei, cycle.borrow) or gas_tok
        if net_profit(gross, gas_tok) < min_extra:
            self._reject_cost(base, trade, gas_tok, min_extra, cycle, book, "simulation gas", gross)
            return False
        if gas_tok + min_extra > min_profit:
            min_profit = gas_tok + min_extra
            built = build_execute(
                self.executor_contract, cycle, self.adapters, trade, min_profit, s.step_slippage_bps
            )

        net = net_profit(trade.gross_profit, gas_tok)
        base = {
            **base,
            "gas_cost_token": gas_tok,
            "predicted_net": net,
            "predicted_net_usd": book.to_usd(net, cycle.borrow),
            "min_profit": min_profit,
            "simulated_profit": sim.profit,
        }
        detail = None
        if sim.profit is not None and sim.profit != trade.gross_profit:
            detail = f"simulated profit {sim.profit} differs from quote {trade.gross_profit}"

        if self.ctx.sender is None or self.ctx.executor is None:
            self.store.add_opportunity(
                **base, status=S.WOULD_EXECUTE, detail=detail or "paper mode: never signs"
            )
            return True

        borrow_usd = book.to_usd(trade.amount, cycle.borrow)
        gas_limit = int((sim.gas or cand.gas_units) * s.gas_limit_multiplier)
        try:
            sent = self.ctx.sender.send(
                self.ctx.executor,
                built.calldata,
                gas_limit,
                self.chain.base_fee(block),
                borrow_usd=borrow_usd,
                cumulative_pnl_usd=self.store.cumulative_net_usd(),
            )
        except (SendRejected, TradeCapError) as exc:
            self.store.add_opportunity(**base, status=S.REJECTED, reason=S.SEND_FAILED, detail=str(exc)[:200])
            log.warning("send refused for %s: %s", cycle.label, exc)
            return False
        opp_id = self.store.add_opportunity(**base, status=S.PENDING, detail=detail, tx_hash=sent.tx_hash)
        self.store.add_execution(
            opportunity_id=opp_id,
            tx_hash=sent.tx_hash,
            status="pending",
            borrow_token=cycle.borrow.address,
            borrow_symbol=cycle.borrow.symbol,
            borrow_decimals=cycle.borrow.decimals,
            amount=trade.amount,
            predicted_profit=trade.gross_profit,
        )
        self.in_flight[sent.tx_hash] = {cycle.buy.key, cycle.sell.key}
        log.info(
            "SENT %s size=%s predicted=%s tx=%s", cycle.label, trade.amount, trade.gross_profit, sent.tx_hash
        )
        return True

    def _reject_quiet(self, base: dict[str, Any], reason: str, key: object, detail: str) -> None:
        """Record a cheap pre-sizing rejection only when it changes for this route.

        Base produces a block every 200 ms; re-recording "pool X is empty" for the same route on every head
        update would bury the rows that matter. Sized rejections and every execution are always recorded.
        """
        cid = base["cycle_id"]
        if self._quiet.get(cid) == (reason, key):
            return
        self._quiet[cid] = (reason, key)
        self.store.add_opportunity(**base, status=S.REJECTED, reason=reason, detail=detail)

    def _reject_cost(
        self,
        base: dict[str, Any],
        trade: SizedTrade,
        gas_tok: int,
        min_extra: int,
        cycle: Cycle,
        book: PriceBook,
        stage: str,
        gross: int | None = None,
    ) -> None:
        gross = trade.gross_profit if gross is None else gross
        net = gross - gas_tok
        self.store.add_opportunity(
            **base,
            gas_cost_token=gas_tok,
            predicted_net=net,
            predicted_net_usd=book.to_usd(net, cycle.borrow),
            min_profit=gas_tok + min_extra,
            status=S.REJECTED,
            reason=S.BELOW_MIN_PROFIT,
            detail=f"gross {gross} < gas {gas_tok} + min profit {min_extra} ({stage})",
        )

    def _simulate(self, calldata: bytes, block: int) -> SimResult:
        if self.ctx.sender is not None and self.ctx.executor is not None:
            return simulate_execute(
                self.chain, self.ctx.executor, self.ctx.sender.address, calldata, "latest"
            )
        return simulate_with_override(
            self.chain, self.registry.flash_lender, self.ctx.sim_owner, calldata, block
        )

    def _gas_cost(self, gas_units: int, block: int, calldata: bytes) -> GasCost:
        """L2 execution gas at this block's base fee + priority fee, plus the OP-stack L1 data fee.

        Base fee and L1 fee are fetched once per block (and per distinct calldata), not per candidate.
        The pre-simulation estimate passes 900 zero bytes, which compress to almost nothing: a deliberate
        LOWER bound on the L1 fee, so the cheap pre-filter never rejects a trade the exact check (real
        calldata, after simulation) would accept.
        """
        if self._fee_block != block:
            self._fee_block, self._base_fee, self._l1_fees = block, self.chain.base_fee(block), {}
        l1 = self._l1_fees.get(calldata)
        if l1 is None:
            l1 = self._l1_fees[calldata] = l1_fee_wei(
                self.chain, self.l1_oracle, calldata, self.settings.fallback_l1_fee_wei, block
            )
        return GasCost(gas_units, self._base_fee + self.settings.priority_fee_wei, l1)

    # ================================================================ receipts
    def reconcile(self, block: int | None = None) -> None:
        pending = self.store.pending_executions()
        if not pending:
            return
        live_pools = [p for p in self.pools.values() if self.adapters[p.dex].has_liquidity(p)]
        book = PriceBook(live_pools, self.registry.weth_token, self.registry.usd)
        for ex in pending:
            try:
                rcpt = self.chain.w3.eth.get_transaction_receipt(ex["tx_hash"])
            except TransactionNotFound:
                self._drop_if_lost(ex, block)
                continue
            gas_used = int(rcpt["gasUsed"])
            gas_wei = gas_used * int(rcpt.get("effectiveGasPrice", 0)) + int(
                str(rcpt.get("l1Fee", 0) or 0), 0
            )
            token = self.registry.tokens.require(ex["borrow_token"])
            gas_tok = book.wei_to_token(gas_wei, token) or 0
            if int(rcpt["status"]) == 1:
                profit = 0
                for ev in self.executor_contract.events.ArbExecuted().process_receipt(rcpt, errors=DISCARD):
                    if ev["address"].lower() == self.executor_contract.address.lower():
                        profit += int(ev["args"]["profit"])
                net = profit - gas_tok
                self.store.update_execution(
                    ex["tx_hash"],
                    status="success",
                    block=int(rcpt["blockNumber"]),
                    realized_profit=profit,
                    gas_used=gas_used,
                    gas_cost_wei=gas_wei,
                    gas_cost_token=gas_tok,
                    realized_net=net,
                    realized_usd=book.to_usd(profit, token),
                    realized_net_usd=book.to_usd(net, token),
                )
                self.store.update_opportunity(ex["opportunity_id"], status=S.EXECUTED)
                log.info("MINED %s profit=%s gas_token=%s", ex["tx_hash"], profit, gas_tok)
            else:
                err = self._revert_reason(ex["tx_hash"], int(rcpt["blockNumber"]))
                self.store.update_execution(
                    ex["tx_hash"],
                    status="reverted",
                    block=int(rcpt["blockNumber"]),
                    realized_profit=0,
                    gas_used=gas_used,
                    gas_cost_wei=gas_wei,
                    gas_cost_token=gas_tok,
                    realized_net=-gas_tok,
                    realized_usd=0.0,
                    realized_net_usd=book.to_usd(-gas_tok, token),
                    error=err,
                )
                self.store.update_opportunity(
                    ex["opportunity_id"], status=S.REVERTED, reason=S.STALE_STATE, detail=err
                )
                log.info("REVERTED %s: %s", ex["tx_hash"], err)
                self._recheck(ex["tx_hash"])  # the gap may still be open, and nothing touched it
            self.in_flight.pop(ex["tx_hash"], None)

    def _drop_if_lost(self, ex: dict[str, Any], block: int | None) -> None:
        """Give up on a transaction no node knows any more, so that it stops locking its pools."""
        if block is None or block - int(ex["sent_block"] or 0) <= self.settings.tx_drop_blocks:
            return
        try:
            self.chain.w3.eth.get_transaction(ex["tx_hash"])
            return  # still in a mempool
        except TransactionNotFound:
            pass
        self.store.update_execution(ex["tx_hash"], status="dropped", error="never mined; unknown to the node")
        if self.ctx.sender is not None:
            self.ctx.sender.forget_sent_nonce()  # else the next send skips the dropped nonce and is stuck too
        self.store.update_opportunity(ex["opportunity_id"], status=S.REJECTED, reason=S.TX_DROPPED)
        self._recheck(ex["tx_hash"])
        self.in_flight.pop(ex["tx_hash"], None)
        log.warning("DROPPED %s after %d blocks", ex["tx_hash"], self.settings.tx_drop_blocks)

    def _recheck(self, tx_hash: str) -> None:
        """Evaluate the pairs of a transaction that did not trade again, without waiting for a pool event."""
        keys = self.in_flight.get(tx_hash, set())
        self._dirty |= {self.pools[k].pair_key for k in keys if k in self.pools}

    def _revert_reason(self, tx_hash: str, block: int) -> str:
        """Replay the reverted tx at the end of its block to recover the revert reason."""
        try:
            tx = self.chain.w3.eth.get_transaction(tx_hash)  # type: ignore[arg-type]
            self.chain.w3.eth.call({"from": tx["from"], "to": tx["to"], "data": tx["input"]}, block)
            return "reverted on-chain (replay succeeded: state changed within the block)"
        except Exception as exc:
            data = getattr(exc, "data", None)
            return "reverted on-chain: " + (decode_revert(data) if data else self.chain.scrub(exc)[:160])
