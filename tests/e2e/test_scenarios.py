"""Hermetic end-to-end scenarios: real engine, real Uniswap bytecode, local anvil, no network.

Every scenario is checked against the invariants that must hold for ANY market, then against the
scenario-specific expectations declared in its YAML file.

Tolerance for realized vs predicted profit is ZERO when no other transaction touched the route's pools
earlier in the same block: V2 legs are quoted with an exact integer replica of UniswapV2Library.getAmountOut
and V3 legs with the protocol's own QuoterV2 (it runs the real swap code and reverts), and the flash premium
replicates the deployed Aave pool's round-up (pinned by contracts/test/fork/BaseFork.t.sol). Any difference would be a bug. When an earlier transaction in the
block did move those pools (the bot cannot see intra-block state), the contract's minProfit check is the
guarantee, so we assert realized >= minProfit instead.
"""

from __future__ import annotations

import json

import pytest
from sim.oracle import USD_PRICE
from sim.scenario import ScenarioResult, all_scenarios, run_scenario

from arbbot import store as S

pytestmark = pytest.mark.e2e

_cache: dict[str, ScenarioResult] = {}


def result(name: str) -> ScenarioResult:
    if name not in _cache:
        r = run_scenario(name)
        print("\n" + "\n".join(r.summary_lines()))
        _cache[name] = r
    return _cache[name]


SCENARIOS = all_scenarios()


def test_all_required_scenarios_exist() -> None:
    required = {
        "profitable_v2_v2",
        "profitable_v3_v2",
        "gap_below_costs",
        "thin_liquidity",
        "race_lost",
        "price_shock_sequence",
        "malicious_flashloan",
        "spoofed_symbol",
    }
    assert required <= set(SCENARIOS)


# ======================================================================================= invariants
@pytest.mark.parametrize("name", SCENARIOS)
def test_invariants(name: str) -> None:
    r = result(name)
    opps = {o["id"]: o for o in r.opportunities}

    # 1. every recorded opportunity has a terminal outcome, and every rejection a machine-readable reason
    for o in r.opportunities:
        assert o["status"] in {S.EXECUTED, S.REJECTED, S.REVERTED}, o
        if o["status"] == S.REJECTED:
            # anvil supports state overrides, so "simulation unavailable" must never happen here
            assert o["reason"] in S.REJECTION_REASONS - {S.SIM_UNAVAILABLE}, o

    # 2. nothing left pending; every sent tx is accounted for
    assert all(e["status"] in ("success", "reverted") for e in r.executions)
    assert r.bot_txs_sent == len(r.executions)

    # 3. the bot never loses tokens: per-token on-chain change equals the DB's realised profit, exactly
    realized: dict[str, int] = {}
    for e in r.executions:
        if e["status"] == "success":
            sym = r.token_symbols[e["borrow_token"].lower()]
            realized[sym] = realized.get(sym, 0) + int(e["realized_profit"])
    for sym, delta in r.bot_deltas.items():
        assert delta >= 0, f"bot lost {sym}"
        assert delta == realized.get(sym, 0), f"{sym}: chain {delta} != db {realized.get(sym, 0)}"

    # 4. executor never keeps or loses anything
    assert r.executor_after == r.executor_before

    # 5. realized == predicted exactly when nobody touched the pools earlier in the block; >= minProfit always
    for e in r.executions:
        if e["status"] != "success":
            continue
        o = opps[e["opportunity_id"]]
        assert int(o["simulated_profit"]) == int(e["predicted_profit"]), "simulation disagrees with quote"
        assert int(e["realized_profit"]) >= int(o["min_profit"])
        if not e["interfered_by"]:
            assert int(e["realized_profit"]) == int(e["predicted_profit"]), e

    # 6. successful trades are net-positive after gas (minProfit includes the gas estimate)
    for e in r.executions:
        if e["status"] == "success":
            assert int(e["realized_net"]) > 0, e

    # 7. a reverted trade costs gas only
    for e in r.executions:
        if e["status"] == "reverted":
            assert int(e["realized_profit"]) == 0 and int(e["gas_cost_wei"]) > 0

    # 8. gas in the DB is exactly the ETH that left the bot's account
    assert r.bot_eth_spent_wei == sum(int(e["gas_cost_wei"]) for e in r.executions)

    # 9. the net USD figure the dashboard shows agrees with a valuation made only from chain balances. The
    #    bot prices with pool mids, which the whales move by up to ~8%; hence 10%, plus a cent of rounding.
    units = {sym: 10 ** r.token_decimals[sym] for sym in r.bot_deltas}
    chain_usd = sum(d / units[sym] * USD_PRICE[sym] for sym, d in r.bot_deltas.items())
    chain_usd -= r.bot_eth_spent_wei / 1e18 * USD_PRICE["WETH"]
    db_usd = sum(e["realized_net_usd"] for e in r.executions)
    assert db_usd == pytest.approx(chain_usd, rel=0.10, abs=0.01)


@pytest.mark.parametrize("name", SCENARIOS)
def test_every_profitable_window_is_taken_or_rejected_with_a_reason(name: str) -> None:
    """sim/oracle.py finds the windows from the protocols' own quotes; the engine must have a row for each."""
    r = result(name)
    rows: dict[tuple[str, str, str], list[dict]] = {}
    for o in sorted(r.opportunities, key=lambda o: o["id"]):
        buy, sell = (a.lower() for a in json.loads(o["pools"]))
        rows.setdefault((o["borrow_token"].lower(), buy, sell), []).append(o)
    for w in r.windows:
        seen = [o for o in rows.get((w.borrow, w.buy, w.sell), []) if o["block"] <= w.block]
        assert seen, f"engine never recorded this window: {w}"
        # The liquidity floor is recorded once per route, not again every block while nothing changes.
        assert seen[-1]["block"] == w.block or seen[-1]["reason"] == S.LIQUIDITY_TOO_LOW, (
            f"window at block {w.block} has no row; latest for the route: {seen[-1]}"
        )
    assert len(r.windows) >= r.spec.expect.get("min_windows", 0), "the oracle saw too few windows"


# ======================================================================================= expectations
@pytest.mark.parametrize("name", SCENARIOS)
def test_expectations(name: str) -> None:
    r = result(name)
    x = r.spec.expect
    reasons = {o["reason"] for o in r.opportunities if o["status"] == S.REJECTED}

    if "min_executed" in x:
        assert len(r.executed) >= x["min_executed"]
    if "max_executed" in x:
        assert len(r.executed) <= x["max_executed"]
    if "min_reverted" in x:
        assert len(r.reverted) >= x["min_reverted"]
    if "max_reverted" in x:
        assert len(r.reverted) <= x["max_reverted"]
    if "bot_txs_sent" in x:
        assert r.bot_txs_sent == x["bot_txs_sent"], "bot nonce changed"
    for reason in x.get("rejected_reasons_include", []):
        assert reason in reasons, f"expected a rejection with reason {reason}, got {reasons}"
    if "some_rejection_detail_contains" in x:
        assert any(
            x["some_rejection_detail_contains"] in (o["detail"] or "")
            for o in r.opportunities
            if o["status"] == S.REJECTED and o["amount"] is not None
        )
    if "executed_route_contains" in x:
        assert any(
            x["executed_route_contains"] in json.dumps(o["route"])
            for o in r.opportunities
            if o["status"] == S.EXECUTED
        )
    if "detected_within_blocks" in x:
        first_block = min(w.block for w in r.windows)  # when the gap appeared, not when we first noticed it
        first_exec = min(o["block"] for o in r.opportunities if o["status"] == S.EXECUTED)
        assert first_exec - first_block < x["detected_within_blocks"]
    if x.get("bot_token_deltas_zero"):
        assert all(v == 0 for v in r.bot_deltas.values())
    if "max_loss_usd" in x:
        assert 0 < r.bot_eth_spent_wei / 1e18 * USD_PRICE["WETH"] <= x["max_loss_usd"]
    if "revert_reason_any_of" in x:
        for e in r.reverted:
            assert any(k in (e["error"] or "") for k in x["revert_reason_any_of"]), e["error"]
            opp = next(o for o in r.opportunities if o["id"] == e["opportunity_id"])
            assert opp["status"] == S.REVERTED and opp["reason"] == S.STALE_STATE
    if x.get("attacks_all_revert"):
        assert r.attacks and all(not a["success"] for a in r.attacks)
    for kind, needle in x.get("attack_reasons", {}).items():
        a = next(a for a in r.attacks if a["kind"] == kind)
        assert needle in a["reason"], a
    if "fake_pools_ignored" in x:
        fake = {addr.lower() for addr in r.extra_tokens.values()}
        ignored = [
            p
            for p in r.pools
            if not p["tracked"] and (p["token0"].lower() in fake or p["token1"].lower() in fake)
        ]
        assert len(ignored) == x["fake_pools_ignored"], r.pools
        assert all("not allowlisted" in (p["note"] or "") for p in ignored)
    if x.get("no_opportunity_touches_fake_pools"):
        fake_pools = {p["address"].lower() for p in r.pools if not p["tracked"]}
        for o in r.opportunities:
            assert not ({a.lower() for a in json.loads(o["pools"])} & fake_pools), o
    if "max_size_fraction_of_thin_pool" in x:
        thin = next(p for p in r.spec.pools if p["dex"] == "SushiV2" and p["pair"] == ["WETH", "DAI"])
        dai_reserve = thin["amounts"][1] * 10**18
        for e in r.executed:
            if e["borrow_symbol"] == "DAI":
                assert int(e["amount"]) <= x["max_size_fraction_of_thin_pool"] * dai_reserve
