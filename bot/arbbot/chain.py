"""Thin web3 wrapper: one HTTP provider, Multicall3 batching, and a few RPC helpers."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from eth_utils.abi import get_abi_output_types
from web3 import Web3
from web3.contract import Contract
from web3.types import BlockIdentifier

from arbbot import abis


def checksum(addr: str) -> str:
    return Web3.to_checksum_address(addr)


def is_loopback_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Call:
    target: str
    data: bytes
    output_types: tuple[str, ...]
    allow_failure: bool = True


class Chain:
    """An RPC endpoint plus the Multicall3 contract used to batch reads."""

    def __init__(self, rpc_url: str, multicall_address: str, timeout: float = 30.0) -> None:
        self.rpc_url = rpc_url
        self.w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": timeout}))
        self.multicall_address = checksum(multicall_address)
        self._mc = self.w3.eth.contract(address=self.multicall_address, abi=abis.MULTICALL3)
        self._contracts: dict[tuple[str, int], Contract] = {}

    # ------------------------------------------------------------------ basics
    @property
    def chain_id(self) -> int:
        return int(self.w3.eth.chain_id)

    def block_number(self) -> int:
        return int(self.w3.eth.block_number)

    def contract(self, address: str, abi: abis.ABI) -> Contract:
        key = (address.lower(), id(abi))
        c = self._contracts.get(key)
        if c is None:
            c = self.w3.eth.contract(address=checksum(address), abi=abi)
            self._contracts[key] = c
        return c

    def has_code(self, address: str, block: BlockIdentifier = "latest") -> bool:
        return len(self.w3.eth.get_code(checksum(address), block_identifier=block)) > 0

    # ------------------------------------------------------------------ calls
    def call(self, address: str, abi: abis.ABI, fn_name: str, *args: Any, block: BlockIdentifier = "latest") -> Any:
        return getattr(self.contract(address, abi).functions, fn_name)(*args).call(block_identifier=block)

    def make_call(self, address: str, abi: abis.ABI, fn_name: str, *args: Any, allow_failure: bool = True) -> Call:
        c = self.contract(address, abi)
        data = c.encode_abi(fn_name, args=list(args))
        fn_abi = c.get_function_by_name(fn_name).abi
        return Call(checksum(address), bytes.fromhex(data[2:]), tuple(get_abi_output_types(fn_abi)), allow_failure)

    def multicall(
        self, calls: Sequence[Call], block: BlockIdentifier = "latest", chunk: int = 150
    ) -> list[tuple[bool, Any]]:
        """Run ``calls`` through Multicall3.aggregate3 in one eth_call per chunk. Returns (ok, decoded)."""
        out: list[tuple[bool, Any]] = []
        for i in range(0, len(calls), chunk):
            part = calls[i : i + chunk]
            raw = self._mc.functions.aggregate3([(c.target, c.allow_failure, c.data) for c in part]).call(
                block_identifier=block
            )
            for c, (ok, ret) in zip(part, raw, strict=True):
                if not ok or (len(ret) == 0 and c.output_types):
                    out.append((False, ret))
                    continue
                decoded = self.w3.codec.decode(list(c.output_types), ret)
                out.append((True, decoded[0] if len(decoded) == 1 else tuple(decoded)))
        return out

    # ------------------------------------------------------------------ fees
    def base_fee(self, block: BlockIdentifier = "latest") -> int:
        blk = self.w3.eth.get_block(block)
        return int(blk.get("baseFeePerGas", 0) or 0)
