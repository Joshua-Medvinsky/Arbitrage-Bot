#!/usr/bin/env python3
"""Mutation check: break each safety-critical line on purpose and prove the test suite notices.

For every mutation: apply it, run the tests that guard that line, and require them to FAIL ("killed").
The original source is always restored (also on Ctrl-C), compiled contract artifacts are rebuilt after a
Solidity mutation, and the script verifies byte-for-byte that every file is back to its original content.

    uv run python scripts/mutation_check.py           # all mutations
    uv run python scripts/mutation_check.py --list
    uv run python scripts/mutation_check.py sender_chain_guard initiator_check

Exit code 0 only if the baseline passes and every mutation is killed.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = [sys.executable, "-m", "pytest", "-q", "-rf", "-p", "no:cacheprovider", "-W", "ignore"]
FORGE = ["forge", "test"]


@dataclass(frozen=True)
class Mutation:
    name: str
    what: str
    file: str
    original: str
    mutated: str
    tests: tuple[tuple[str, ...], ...]  # commands; the mutation is killed if ANY of them fails
    cwd: str = "."


MUTATIONS = [
    Mutation(
        "cost_sign_flip",
        "costs.py: net profit ADDS gas instead of subtracting it",
        "bot/arbbot/strategy/costs.py",
        "    return gross_profit - gas_cost_in_token",
        "    return gross_profit + gas_cost_in_token",
        (
            (
                *PY,
                "tests/unit/test_strategy.py",
                "tests/e2e/test_scenarios.py",
                "-k",
                "net_profit or gap_below_costs",
            ),
        ),
    ),
    Mutation(
        "cost_drop_l1_fee",
        "costs.py: total gas cost drops the OP-stack L1 data fee",
        "bot/arbbot/strategy/costs.py",
        "        return self.l2_wei + self.l1_fee_wei",
        "        return self.l2_wei",
        ((*PY, "tests/unit/test_strategy.py", "-k", "gas_cost"),),
    ),
    Mutation(
        "initiator_check",
        "ArbExecutor: callback no longer checks initiator == address(this)",
        "contracts/src/ArbExecutor.sol",
        "        if (initiator != address(this)) revert UnauthorizedInitiator(initiator);",
        "",
        ((*FORGE, "--match-test", "attack"),),
        cwd="contracts",
    ),
    Mutation(
        "lender_check",
        "ArbExecutor: callback no longer checks msg.sender == Aave pool",
        "contracts/src/ArbExecutor.sol",
        "        if (msg.sender != address(AAVE_POOL)) revert UnauthorizedLender(msg.sender);",
        "",
        ((*FORGE, "--match-test", "attack"),),
        cwd="contracts",
    ),
    Mutation(
        "min_profit",
        "ArbExecutor: minProfit is no longer enforced",
        "contracts/src/ArbExecutor.sol",
        "        if (balance < floor + minProfit) {",
        "        if (false) {",
        ((*FORGE,),),
        cwd="contracts",
    ),
    Mutation(
        "token_by_symbol",
        "tokens.py: identify() falls back to the token's self-reported symbol",
        "bot/arbbot/tokens.py",
        "        return self.resolve(address)",
        "        return self.resolve(address) or next((t for t in self if t.symbol == onchain_symbol), None)",
        (
            (
                *PY,
                "tests/unit/test_safety.py",
                "tests/e2e/test_scenarios.py",
                "-k",
                "identify or spoofed_symbol",
            ),
        ),
    ),
    Mutation(
        "sender_chain_guard",
        "sender.py: chain-id guard bypassed (any chain id accepted)",
        "bot/arbbot/execution/sender.py",
        "    if rpc_chain_id != LOCAL_CHAIN_ID:",
        "    if False:",
        (
            (
                *PY,
                "tests/unit/test_safety.py",
                "tests/integration/test_local_chain.py",
                "-k",
                "guard or sender",
            ),
        ),
    ),
    Mutation(
        "premium_rounding",
        "sizing.py: flash premium rounded half-up (old Aave) instead of up (deployed Base pool)",
        "bot/arbbot/strategy/sizing.py",
        "    return -(-(amount * premium_bps) // 10_000)",
        "    return (amount * premium_bps + 5_000) // 10_000",
        ((*PY, "tests/unit/test_math.py", "-k", "premium"),),
    ),
]


def run(cmd: tuple[str, ...], cwd: str) -> tuple[bool, str]:
    r = subprocess.run(cmd, cwd=ROOT / cwd, capture_output=True, text=True, timeout=1800)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def tail(out: str, n: int = 6) -> str:
    return "\n".join(out.splitlines()[-n:])


def failing_tests(out: str) -> list[str]:
    """Names of the tests that failed, from pytest's 'FAILED path::test' or forge's '[FAIL...] test()' lines."""
    names = re.findall(r"^FAILED (\S+?)(?: - |$)", out, flags=re.M)
    names += re.findall(r"^\[FAIL[^\]]*\] (\w+)\(", out, flags=re.M)
    return list(dict.fromkeys(n.split("/")[-1] for n in names))


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    if a.list:
        for m in MUTATIONS:
            print(f"{m.name:20} {m.what}")
        return 0
    chosen = [m for m in MUTATIONS if not a.names or m.name in a.names]
    unknown = set(a.names) - {m.name for m in MUTATIONS}
    if unknown:
        print(f"unknown mutation(s): {', '.join(sorted(unknown))}")
        return 2

    files = {m.file: (ROOT / m.file) for m in chosen}
    originals = {f: p.read_bytes() for f, p in files.items()}
    hashes = {f: sha(p) for f, p in files.items()}

    def restore() -> None:
        for f, p in files.items():
            if p.read_bytes() != originals[f]:
                p.write_bytes(originals[f])

    def on_signal(signum: int, _frame: object) -> None:
        restore()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    for m in chosen:  # every target line must exist exactly once, or the mutation would test nothing
        n = originals[m.file].decode().count(m.original)
        if n != 1:
            print(f"[{m.name}] target line found {n} times in {m.file}; update the mutation")
            return 2

    print("baseline: the guarding tests must pass on unmodified code")
    for cmd, cwd in sorted({(c, m.cwd) for m in chosen for c in m.tests}):
        ok, out = run(cmd, cwd)
        if not ok:
            print(f"  BASELINE FAILS: {' '.join(cmd)}\n{tail(out)}")
            return 1
    print("  ok\n")

    results: list[tuple[Mutation, bool, float]] = []
    touched_contracts = False
    try:
        for m in chosen:
            path = files[m.file]
            src = originals[m.file].decode()
            path.write_text(src.replace(m.original, m.mutated, 1))
            touched_contracts |= m.file.endswith(".sol")
            t0 = time.time()
            killed, out, killers = False, "", []
            for cmd in m.tests:
                ok, out = run(cmd, m.cwd)
                if not ok:
                    killed, killers = True, failing_tests(out)
                    break
            path.write_bytes(originals[m.file])
            dt = time.time() - t0
            results.append((m, killed, dt))
            print(f"[{'KILLED ' if killed else 'SURVIVED'}] {m.name:20} {m.what}  ({dt:.1f}s)")
            if killed:
                print(f"           killed by: {', '.join(killers) or '(see output: no test names parsed)'}")
            else:
                print("    tests still pass with this line broken:\n    " + tail(out).replace("\n", "\n    "))
    finally:
        restore()
        if touched_contracts:  # do not leave artifacts compiled from mutated source
            run(("forge", "build"), "contracts")

    for f, p in files.items():
        assert sha(p) == hashes[f], f"{f} was not restored"
    survived = [m for m, k, _ in results if not k]
    print(
        f"\n{len(results) - len(survived)}/{len(results)} mutations killed; all sources restored byte-for-byte"
    )
    return 1 if survived else 0


if __name__ == "__main__":
    raise SystemExit(main())
