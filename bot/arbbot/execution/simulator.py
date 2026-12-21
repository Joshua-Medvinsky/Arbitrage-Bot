"""Simulate an ArbExecutor.execute call before sending it (eth_call + eth_estimateGas)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from eth_utils import function_abi_to_4byte_selector
from web3 import Web3
from web3.exceptions import ContractCustomError, ContractLogicError, ContractPanicError

from arbbot.abis import ABI, executor_abi, forge_artifact
from arbbot.chain import Chain, checksum


@dataclass(frozen=True)
class SimResult:
    ok: bool
    profit: int | None = None
    gas: int | None = None
    error: str | None = None
    reverted: bool = True  # False: the RPC could not answer, so nothing is known about the trade


_REVERTS = (ContractCustomError, ContractLogicError, ContractPanicError)


def error_selectors(abi: ABI) -> dict[bytes, tuple[str, list[str]]]:
    out: dict[bytes, tuple[str, list[str]]] = {}
    for item in abi:
        if item.get("type") == "error":
            types = [i["type"] for i in item.get("inputs", [])]
            sel = function_abi_to_4byte_selector(
                {"type": "function", "name": item["name"], "inputs": item.get("inputs", [])}
            )
            out[bytes(sel)] = (item["name"], types)
    return out


_KNOWN = None


def decode_revert(data: Any) -> str:
    """Human-readable reason for revert data (ArbExecutor custom errors, Error(string), panics)."""
    global _KNOWN
    if _KNOWN is None:
        _KNOWN = error_selectors(executor_abi())
    raw: bytes
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
    elif isinstance(data, str) and data.startswith("0x"):
        raw = bytes.fromhex(data[2:])
    else:
        return str(data)
    if len(raw) < 4:
        return "revert(empty)"
    sel, body = raw[:4], raw[4:]
    if sel in _KNOWN:
        name, types = _KNOWN[sel]
        try:
            args = Web3().codec.decode(types, body) if types else ()
        except Exception:
            args = ()
        return f"{name}({', '.join(str(a) for a in args)})"
    if sel == bytes.fromhex("08c379a0"):
        try:
            return f"Error({Web3().codec.decode(['string'], body)[0]!r})"
        except Exception:
            return "Error(?)"
    if sel == bytes.fromhex("4e487b71"):
        return f"Panic({int.from_bytes(body[:32], 'big')})"
    return "0x" + raw.hex()


def _revert_reason(exc: Exception) -> str:
    data = getattr(exc, "data", None)
    if isinstance(exc, _REVERTS) and data:
        return decode_revert(data)
    msg = str(exc)
    return msg[:200]


def simulate_execute(
    chain: Chain, executor: str, sender: str, calldata: bytes, block: int | str = "latest"
) -> SimResult:
    tx: dict[str, Any] = {"from": checksum(sender), "to": checksum(executor), "data": "0x" + calldata.hex()}
    try:
        ret = chain.w3.eth.call(tx, block_identifier=block)  # type: ignore[arg-type]
        profit = int(Web3().codec.decode(["uint256"], ret)[0])
        gas = int(chain.w3.eth.estimate_gas(tx, block_identifier=block))  # type: ignore[arg-type]
        return SimResult(True, profit=profit, gas=gas)
    except Exception as exc:
        return SimResult(False, error=_revert_reason(exc), reverted=isinstance(exc, _REVERTS))


def executor_runtime_with_immutables(aave_pool: str) -> str:
    """ArbExecutor runtime bytecode with its AAVE_POOL immutable filled in (for state-override simulation)."""
    art = forge_artifact("ArbExecutor")
    code = bytearray(bytes.fromhex(art["deployedBytecode"]["object"].removeprefix("0x")))
    word = bytes(12) + bytes.fromhex(checksum(aave_pool)[2:])
    for refs in art["deployedBytecode"].get("immutableReferences", {}).values():
        for ref in refs:
            code[ref["start"] : ref["start"] + ref["length"]] = word
    return "0x" + code.hex()


def simulate_with_override(
    chain: Chain, aave_pool: str, owner: str, calldata: bytes, block: int | str = "latest"
) -> SimResult:
    """Paper mode: run ArbExecutor.execute on the live chain without deploying it, via eth_call state override.

    The contract code is placed at a throwaway address and its Ownable `_owner` slot (slot 0) set to `owner`.
    """
    fake = "0x00000000000000000000000000000000a5b0a5b0"
    override = {
        checksum(fake): {
            "code": executor_runtime_with_immutables(aave_pool),
            "stateDiff": {"0x" + "00" * 32: "0x" + "00" * 12 + checksum(owner)[2:].lower()},
        }
    }
    tx = {"from": checksum(owner), "to": checksum(fake), "data": "0x" + calldata.hex()}
    try:
        ret = chain.w3.eth.call(tx, block, override)  # type: ignore[arg-type]
        profit = int(Web3().codec.decode(["uint256"], ret)[0])
        try:  # not every endpoint takes overrides here; the caller then keeps its own estimate
            gas = int(chain.w3.eth.estimate_gas(tx, block, override))  # type: ignore[arg-type]
        except Exception:
            gas = None
        return SimResult(True, profit=profit, gas=gas)
    except Exception as exc:
        return SimResult(False, error=_revert_reason(exc), reverted=isinstance(exc, _REVERTS))
