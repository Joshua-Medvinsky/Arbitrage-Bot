"""Pick a healthy free public Base RPC: right chain, archive state at the pinned fork block, no rate limiting."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

WETH = "0x4200000000000000000000000000000000000006"
TOTAL_SUPPLY = "0x18160ddd"


@dataclass
class ProbeResult:
    url: str
    ok: bool = False
    latency_ms: int | None = None
    head: int | None = None
    archive_ok: bool = False
    burst_ok: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    def line(self) -> str:
        status = "OK  " if self.ok else "FAIL"
        return (
            f"{status} {self.url:44} latency={self.latency_ms}ms head={self.head} "
            f"archive@pin={'yes' if self.archive_ok else 'no'} burst={self.burst_ok}/10"
            + (f" error={self.error}" if self.error else "")
        )


def _rpc(url: str, method: str, params: list[Any], timeout: float = 10.0) -> Any:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", "User-Agent": "arbbot-rpc-probe/2.0"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read())
    if "error" in resp:
        raise RuntimeError(str(resp["error"].get("message", resp["error"]))[:120])
    return resp["result"]


def probe_one(url: str, fork_block: int) -> ProbeResult:
    res = ProbeResult(url)
    try:
        t = time.time()
        chain_id = _rpc(url, "eth_chainId", [])
        res.latency_ms = int((time.time() - t) * 1000)
        if chain_id != "0x2105":
            res.error = f"wrong chain {chain_id}"
            return res
        res.head = int(_rpc(url, "eth_blockNumber", []), 16)
        out = _rpc(url, "eth_call", [{"to": WETH, "data": TOTAL_SUPPLY}, hex(fork_block)])
        res.archive_ok = isinstance(out, str) and len(out) > 2
        for _ in range(10):
            try:
                _rpc(url, "eth_blockNumber", [], timeout=5)
                res.burst_ok += 1
            except Exception:
                pass
        res.ok = res.archive_ok and res.burst_ok == 10
        if not res.archive_ok:
            res.error = "no state at pinned block"
        elif res.burst_ok < 10:
            res.error = "rate limited"
    except urllib.error.HTTPError as e:
        res.error = f"HTTP {e.code}"
    except Exception as e:
        res.error = f"{type(e).__name__}: {str(e)[:80]}"
    return res


def probe(
    urls: list[str], fork_block: int, stop_at_first: bool = True
) -> tuple[str | None, list[ProbeResult]]:
    results: list[ProbeResult] = []
    for u in urls:
        r = probe_one(u, fork_block)
        results.append(r)
        if r.ok and stop_at_first:
            return u, results
    best = next((r.url for r in results if r.ok), None)
    return best, results
