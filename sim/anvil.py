"""Start/stop a local anvil node (hermetic or Base fork) and drive it via its RPC cheat methods."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from types import TracebackType
from typing import Any

from web3 import Web3

from arbbot.config import LOCAL_CHAIN_ID

#: anvil's default mnemonic accounts (public test keys; never hold real value anywhere).
DEV_KEYS = [
    "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
    "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
    "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6",
    "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a",
    "0x8b3a350cf5c34c9194ca85829a2df0ec3153be0318b5e2d3348e872092edffba",
]


#: Hermetic chains run on a fixed timeline: genesis at this timestamp and exactly ``BLOCK_INTERVAL_S`` seconds
#: per block. With wall-clock timestamps, whether two blocks share a second decides whether Uniswap V2/V3 write
#: their price oracles, which changes gasUsed (and so net USD) from run to run.
GENESIS_TIMESTAMP = 1_767_225_600  # 2026-01-01T00:00:00Z
BLOCK_INTERVAL_S = 2


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Anvil:
    """``with Anvil() as node:`` starts a fresh anvil on a free port, chain id 31337."""

    def __init__(
        self,
        fork_url: str | None = None,
        fork_block: int | None = None,
        base_fee_wei: int | None = None,
        extra_args: tuple[str, ...] = (),
        startup_timeout_s: float = 90.0,
    ) -> None:
        if shutil.which("anvil") is None:
            raise RuntimeError("anvil not found on PATH - install Foundry (https://getfoundry.sh)")
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.fork_url = fork_url
        self.fork_block = fork_block
        self.base_fee_wei = base_fee_wei
        self.extra_args = extra_args
        self.startup_timeout_s = startup_timeout_s
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = Path(tempfile.mkstemp(prefix="anvil-", suffix=".log")[1])
        self.w3 = Web3(Web3.HTTPProvider(self.url, request_kwargs={"timeout": 120}))

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> Anvil:
        args = [
            "anvil",
            "--port",
            str(self.port),
            "--chain-id",
            str(LOCAL_CHAIN_ID),
            "--accounts",
            str(len(DEV_KEYS)),
        ]
        if self.fork_url:
            args += [
                "--fork-url",
                self.fork_url,
                "--retries",
                "8",
                "--fork-retry-backoff",
                "1000",
                "--timeout",
                "60000",
            ]
            if self.fork_block is not None:
                args += ["--fork-block-number", str(self.fork_block)]
        else:
            args += ["--timestamp", str(GENESIS_TIMESTAMP)]
        if self.base_fee_wei is not None:
            args += ["--block-base-fee-per-gas", str(self.base_fee_wei)]
        args += list(self.extra_args)
        log = self.log_path.open("wb")
        self.proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, env={**os.environ})
        deadline = time.time() + self.startup_timeout_s
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"anvil exited early ({self.proc.returncode}); log: {self.log_path.read_text()[-2000:]}"
                )
            try:
                if self.w3.eth.chain_id == LOCAL_CHAIN_ID:
                    if not self.fork_url:
                        self.rpc("anvil_setBlockTimestampInterval", [BLOCK_INTERVAL_S])
                    return self
            except Exception:
                time.sleep(0.25)
        self.stop()
        raise RuntimeError(f"anvil did not start within {self.startup_timeout_s}s; log: {self.log_path}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def __enter__(self) -> Anvil:
        return self.start()

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.stop()

    # ---------------------------------------------------------------- cheats
    def rpc(self, method: str, params: list[Any] | None = None) -> Any:
        resp = self.w3.provider.make_request(method, params or [])  # type: ignore[arg-type]
        if "error" in resp:
            raise RuntimeError(f"{method}: {resp['error']}")
        return resp.get("result")

    def mine(self, blocks: int = 1) -> int:
        for _ in range(blocks):
            if self.base_fee_wei is not None:
                self.rpc("anvil_setNextBlockBaseFeePerGas", [hex(self.base_fee_wei)])
            self.rpc("evm_mine")
        return int(self.w3.eth.block_number)

    def set_automine(self, enabled: bool) -> None:
        self.rpc("evm_setAutomine", [enabled])

    def set_balance(self, address: str, wei: int) -> None:
        self.rpc("anvil_setBalance", [Web3.to_checksum_address(address), hex(wei)])

    def impersonate(self, address: str) -> None:
        self.rpc("anvil_impersonateAccount", [Web3.to_checksum_address(address)])

    def stop_impersonating(self, address: str) -> None:
        self.rpc("anvil_stopImpersonatingAccount", [Web3.to_checksum_address(address)])

    def snapshot(self) -> str:
        return str(self.rpc("evm_snapshot"))

    def revert(self, snap: str) -> None:
        self.rpc("evm_revert", [snap])

    def pending_count(self) -> int:
        status = self.rpc("txpool_status")
        return int(status.get("pending", "0x0"), 16)
