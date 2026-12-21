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
from eth_typing import ChecksumAddress
from eth_utils.abi import get_abi_output_types
from web3 import Web3
from web3.contract import Contract
from web3.providers.rpc import HTTPProvider
from web3.types import BlockIdentifier, RPCEndpoint, RPCResponse

from arbbot import abis


def checksum(addr: str) -> ChecksumAddress:
    return Web3.to_checksum_address(addr)


def is_loopback_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def redact_url(url: str) -> str:
    """Scheme, host and port only. Providers put API keys in the path, the query or the user info."""
    u = urlparse(url)
    rest = "/…" if u.path.strip("/") or u.query else ""
    return f"{u.scheme}://{u.hostname}{':' + str(u.port) if u.port else ''}{rest}"


log = logging.getLogger(__name__)

_FAILOVER_CODES = {-32005, -32016, -32090, -32001, 429}
_FAILOVER_PHRASES = (
    "rate limit",
    "too many requests",
    "request limit",
    "block not found",
    "header not found",
    "unknown block",
)


def _endpoint_specific_error(resp: RPCResponse) -> bool:
    """JSON-RPC errors that another endpoint may not have: throttling, or a head behind the block we asked for.
    Reverts and invalid-argument errors are NOT in this set, so they are returned to the caller unchanged."""
    err = resp.get("error") if isinstance(resp, dict) else None
    if not isinstance(err, dict):
        return False
    msg = str(err.get("message", "")).lower()
    if err.get("code") == 3 or "revert" in msg:
        return False
    return err.get("code") in _FAILOVER_CODES or any(p in msg for p in _FAILOVER_PHRASES)


class FailoverHTTPProvider(HTTPProvider):
    """HTTP provider over several equivalent endpoints, in order of preference.

    Public Base RPCs throttle sustained load and lag each other by up to tens of blocks. Each request goes to
    the most-preferred endpoint that is not cooling down. On HTTP errors, connection errors, timeouts,
    throttling or "block not found", that endpoint cools down briefly and the request moves to the next one;
    the preferred endpoint is used again as soon as its cooldown ends. Reverts are returned unchanged.
    """

    def __init__(
        self, urls: Sequence[str], timeout: float = 30.0, max_rounds: int = 3, cooldown_s: float = 3.0
    ) -> None:
        if not urls:
            raise ValueError("at least one RPC URL is required")
        super().__init__(urls[0], request_kwargs={"timeout": timeout}, exception_retry_configuration=None)
        self.urls = list(urls)
        self.max_rounds = max_rounds
        self.cooldown_s = cooldown_s
        self._cool_until = [0.0] * len(self.urls)
        self.failovers = 0

    def _order(self) -> list[int]:
        now = time.monotonic()
        ready = [i for i in range(len(self.urls)) if self._cool_until[i] <= now]
        cooling = sorted(
            (i for i in range(len(self.urls)) if self._cool_until[i] > now), key=self._cool_until.__getitem__
        )
        return ready + cooling

    def _missing_block(self, method: str, params: Any, resp: RPCResponse) -> bool:
        """A numbered block the endpoint does not have yet is ``result: null``, not a JSON-RPC error."""
        return (
            method == "eth_getBlockByNumber"
            and resp.get("result") is None
            and "error" not in resp
            and str(params[0]).startswith("0x")
        )

    def _behind(self, params: Any) -> bool:
        """True if the current endpoint's head is below the ``toBlock`` of a log query. Nodes clamp such a
        query to their own head and return a partial answer that looks complete."""
        to_block = params[0].get("toBlock")
        if len(self.urls) == 1 or not str(to_block).startswith("0x"):
            return False
        head = super().make_request(RPCEndpoint("eth_blockNumber"), []).get("result")
        return head is None or int(head, 16) < int(to_block, 16)

    def make_request(self, method: RPCEndpoint, params: Any) -> RPCResponse:
        last_exc: Exception | None = None
        last_resp: RPCResponse | None = None
        for rnd in range(self.max_rounds):
            for i in self._order():
                self.endpoint_uri = self.urls[i]  # type: ignore[assignment]
                try:
                    if method == "eth_getLogs" and self._behind(params):
                        raise requests.ConnectionError(f"endpoint #{i} is behind the requested toBlock")
                    resp = super().make_request(method, params)
                except (requests.RequestException, ValueError) as exc:  # ValueError: a body that is not JSON
                    last_exc, last_resp = exc, None
                else:
                    if not _endpoint_specific_error(resp) and not self._missing_block(method, params, resp):
                        return resp
                    last_exc, last_resp = None, resp
                self._cool_until[i] = time.monotonic() + self.cooldown_s
                self.failovers += 1
                log.debug("rpc endpoint #%d failed %s: %s", i, method, str(last_exc or last_resp)[:160])
            if len(self.urls) == 1 or rnd + 1 < self.max_rounds:
                time.sleep(min(0.5 * 2**rnd, 4.0))
        if last_resp is not None:
            return last_resp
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

    def scrub(self, err: object) -> str:
        """``str(err)`` without RPC paths or credentials: HTTP errors quote the URL, and stored errors are shown
        in the dashboard."""
        text = str(err)
        for url in self.rpc_urls:
            u = urlparse(url)
            secrets = [url, f"{u.path}?{u.query}" if u.query else "", u.path, u.query, u.password or ""]
            for secret in secrets:
                if len(secret.strip("/")) >= 8:
                    text = text.replace(secret, "/…")
        return text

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
    def call(
        self, address: str, abi: abis.ABI, fn_name: str, *args: Any, block: BlockIdentifier = "latest"
    ) -> Any:
        return getattr(self.contract(address, abi).functions, fn_name)(*args).call(block_identifier=block)

    def make_call(
        self, address: str, abi: abis.ABI, fn_name: str, *args: Any, allow_failure: bool = True
    ) -> Call:
        c = self.contract(address, abi)
        data = c.encode_abi(fn_name, args=list(args))
        fn_abi = c.get_function_by_name(fn_name).abi
        return Call(
            checksum(address), bytes.fromhex(data[2:]), tuple(get_abi_output_types(fn_abi)), allow_failure
        )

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
