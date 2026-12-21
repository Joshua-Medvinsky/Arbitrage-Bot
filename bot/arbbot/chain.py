"""Thin web3 wrapper: an HTTP provider with endpoint failover, Multicall3 batching, and a few RPC helpers."""

from __future__ import annotations

import ipaddress
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests
from eth_utils.abi import get_abi_output_types
from web3 import Web3
from web3.contract import Contract
from web3.providers.rpc import HTTPProvider
from web3.types import BlockIdentifier, RPCEndpoint, RPCResponse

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


log = logging.getLogger(__name__)

_RATE_LIMIT_CODES = {-32005, -32016, -32090, 429}


def _is_rate_limited(resp: RPCResponse) -> bool:
    err = resp.get("error") if isinstance(resp, dict) else None
    if not isinstance(err, dict):
        return False
    msg = str(err.get("message", "")).lower()
    return err.get("code") in _RATE_LIMIT_CODES or "rate limit" in msg or "too many requests" in msg


class FailoverHTTPProvider(HTTPProvider):
    """HTTP provider over several equivalent endpoints.

    Public Base RPCs throttle sustained load. On HTTP 429/5xx, connection errors, timeouts or a JSON-RPC
    rate-limit error it moves to the next endpoint (with a short backoff once every endpoint was tried),
    so a read-only follower keeps pace with the chain. Reverts and other JSON-RPC errors are returned as is.
    """

    def __init__(self, urls: Sequence[str], timeout: float = 30.0, max_rounds: int = 3) -> None:
        if not urls:
            raise ValueError("at least one RPC URL is required")
        super().__init__(urls[0], request_kwargs={"timeout": timeout}, exception_retry_configuration=None)
        self.urls = list(urls)
        self.max_rounds = max_rounds
        self._active = 0
        self.failovers = 0

    @property
    def active_url(self) -> str:
        return self.urls[self._active]

    def _advance(self, why: str) -> None:
        if len(self.urls) > 1:
            log.debug("rpc failover from endpoint #%d: %s", self._active, why)
        self._active = (self._active + 1) % len(self.urls)
        self.endpoint_uri = self.urls[self._active]  # type: ignore[assignment]
        self.failovers += 1

    def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
        attempts = self.max_rounds * len(self.urls)
        last_exc: Exception | None = None
        resp: RPCResponse | None = None
        for attempt in range(attempts):
            try:
                resp = super().make_request(method, params)
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else 0
                if status != 429 and status < 500:
                    raise
                last_exc = exc
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = exc
            else:
                if not _is_rate_limited(resp):
                    return resp
                last_exc = None
            self._advance(str(last_exc or "json-rpc rate limit")[:120])
            if (attempt + 1) % len(self.urls) == 0:
                time.sleep(min(0.5 * 2 ** ((attempt + 1) // len(self.urls) - 1), 4.0))
        if resp is not None and last_exc is None:
            return resp
        assert last_exc is not None
        raise last_exc


@dataclass(frozen=True)
class Call:
    target: str
    data: bytes
    output_types: tuple[str, ...]
    allow_failure: bool = True


class Chain:
    """An RPC endpoint plus the Multicall3 contract used to batch reads."""

    def __init__(self, rpc_url: str | Sequence[str], multicall_address: str, timeout: float = 30.0) -> None:
        urls = [rpc_url] if isinstance(rpc_url, str) else list(rpc_url)
        self.rpc_urls: tuple[str, ...] = tuple(urls)
        self.rpc_url = urls[0]
        self.provider = FailoverHTTPProvider(urls, timeout=timeout)
        self.w3 = Web3(self.provider)
        # We never send unsigned transactions or resolve ENS names. The validation middleware would add two
        # eth_chainId round trips to every eth_call, doubling load on rate-limited public endpoints. Chain-id
        # safety lives in execution/sender.py, which signs with our own constant and re-queries chain_id.
        for name in ("validation", "ens_name_to_address", "gas_price_strategy"):
            self.w3.middleware_onion.remove(name)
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
