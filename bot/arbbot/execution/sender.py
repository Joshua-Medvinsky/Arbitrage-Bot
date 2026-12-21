"""The ONLY place that signs transactions. Refuses to sign for any network it is not explicitly allowed to.

Default policy: sign only for the local anvil chain id (31337) and only over a loopback RPC. Both the
hermetic chain and the Base fork are started by us with ``--chain-id 31337``; the transaction's chainId is
taken from our own constant, never from the RPC, so a signature produced here is invalid on Base mainnet even
if the RPC were misreporting its chain id.

Real-network signing requires ALL of: mode == "live", ``ARBBOT_LIVE`` == LIVE_OPT_IN_PHRASE, the RPC reporting
Base's chain id, the trade under ``live_max_borrow_usd``, and cumulative realised PnL above ``-max_loss_usd``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_typing import ChecksumAddress
from web3.exceptions import TransactionNotFound, Web3RPCError

from arbbot.chain import Chain, checksum, is_loopback_url, redact_url
from arbbot.config import BASE_CHAIN_ID, LIVE_OPT_IN_PHRASE, LOCAL_CHAIN_ID, Settings

log = logging.getLogger("arbbot.sender")

#: How long our own nonce counter overrides an RPC "pending" count that has not caught up with our last send.
NONCE_MEMORY_S = 3.0


class TradeCapError(RuntimeError):
    """This trade is above the per-trade cap. Skip the trade; unlike SendGuardError, do not stop the bot."""


class SendRejected(RuntimeError):
    """The node refused the transaction and does not know it: nothing was sent."""


class SendGuardError(RuntimeError):
    """Raised when signing/sending is not allowed in the current configuration."""


def live_enabled(settings: Settings) -> bool:
    return settings.mode == "live" and settings.live == LIVE_OPT_IN_PHRASE


def allowed_signing_chain_id(settings: Settings, rpc_chain_id: int, rpc_url: str | Sequence[str]) -> int:
    """Return the chain id to sign with, or raise SendGuardError. ``rpc_url`` may list several endpoints."""
    if settings.mode == "paper":
        raise SendGuardError("paper mode never signs transactions")
    if live_enabled(settings):
        if rpc_chain_id != BASE_CHAIN_ID:
            raise SendGuardError(f"live mode only targets Base ({BASE_CHAIN_ID}); RPC reports {rpc_chain_id}")
        return BASE_CHAIN_ID
    if rpc_chain_id != LOCAL_CHAIN_ID:
        raise SendGuardError(
            f"refusing to sign for chain {rpc_chain_id}: only the local anvil chain {LOCAL_CHAIN_ID} is allowed "
            f"(live trading requires mode=live and ARBBOT_LIVE={LIVE_OPT_IN_PHRASE})"
        )
    urls = [rpc_url] if isinstance(rpc_url, str) else list(rpc_url)
    if not urls or not all(is_loopback_url(u) for u in urls):
        raise SendGuardError(
            f"refusing to sign: chain {LOCAL_CHAIN_ID} must be served from a loopback RPC, "
            f"got {[redact_url(u) for u in urls]}"
        )
    return LOCAL_CHAIN_ID


def check_live_caps(settings: Settings, borrow_usd: float | None, cumulative_pnl_usd: float) -> None:
    """Limits for real networks; never signs. The cumulative-loss kill switch raises SendGuardError, which stops
    the bot. The per-trade cap raises TradeCapError, which only skips the trade."""
    if cumulative_pnl_usd <= -settings.max_loss_usd:
        raise SendGuardError(
            f"live kill switch: cumulative PnL ${cumulative_pnl_usd:,.2f} is at or below -${settings.max_loss_usd:,.2f}"
        )
    if borrow_usd is None:
        raise TradeCapError("live cap: this borrow has no USD price, so its size cannot be bounded")
    if borrow_usd > settings.live_max_borrow_usd:
        raise TradeCapError(
            f"live cap: borrow ${borrow_usd:,.2f} exceeds live_max_borrow_usd ${settings.live_max_borrow_usd:,.2f}"
        )


@dataclass(frozen=True)
class SentTx:
    tx_hash: str
    nonce: int
    gas_limit: int
    max_fee_per_gas: int
    priority_fee: int


class Sender:
    def __init__(self, chain: Chain, settings: Settings, private_key: str) -> None:
        self.chain = chain
        self.settings = settings
        self.sign_chain_id = allowed_signing_chain_id(settings, chain.chain_id, chain.rpc_urls)
        self.account: LocalAccount = Account.from_key(private_key)
        self._last_sent: tuple[int, float] | None = None  # (nonce, monotonic time)

    @property
    def address(self) -> ChecksumAddress:
        return checksum(self.account.address)

    def send(
        self,
        to: str,
        calldata: bytes,
        gas_limit: int,
        base_fee: int,
        *,
        borrow_usd: float | None = None,
        cumulative_pnl_usd: float = 0.0,
    ) -> SentTx:
        # Re-check on every send: the endpoint could have changed under us.
        allowed = allowed_signing_chain_id(self.settings, self.chain.chain_id, self.chain.rpc_urls)
        if allowed != self.sign_chain_id:
            raise SendGuardError("signing chain changed since start-up")
        if self.sign_chain_id != LOCAL_CHAIN_ID:  # anything that is not our own anvil is capped
            check_live_caps(self.settings, borrow_usd, cumulative_pnl_usd)

        nonce = int(self.chain.w3.eth.get_transaction_count(self.address, "pending"))
        if self._last_sent is not None and time.monotonic() - self._last_sent[1] < NONCE_MEMORY_S:
            nonce = max(nonce, self._last_sent[0] + 1)
        priority = self.settings.priority_fee_wei
        max_fee = base_fee * 2 + priority
        tx: dict[str, Any] = {
            "type": 2,
            "chainId": self.sign_chain_id,
            "nonce": nonce,
            "to": checksum(to),
            "value": 0,
            "data": "0x" + calldata.hex(),
            "gas": gas_limit,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": priority,
        }
        signed = self.account.sign_transaction(tx)
        # The hash is ours, not the RPC's: a lost response or "already known" must not lose track of a live tx.
        tx_hash = "0x" + bytes(signed.hash).hex()
        try:
            self.chain.w3.eth.send_raw_transaction(signed.raw_transaction)
        except Web3RPCError as exc:
            if not self._known(tx_hash):
                raise SendRejected(self.chain.scrub(exc)[:200]) from exc
            log.warning("node reported %s for %s, which it already has", self.chain.scrub(exc)[:120], tx_hash)
        except Exception as exc:  # outcome unknown: track it, reconcile() finds the receipt or drops it
            log.warning(
                "no answer to eth_sendRawTransaction for %s: %s", tx_hash, self.chain.scrub(exc)[:160]
            )
        self._last_sent = (nonce, time.monotonic())
        return SentTx(tx_hash, nonce, gas_limit, max_fee, priority)

    def forget_sent_nonce(self) -> None:
        """A transaction we sent is gone for good. Its nonce is free again, and the node's count is right."""
        self._last_sent = None

    def _known(self, tx_hash: str) -> bool:
        try:
            self.chain.w3.eth.get_transaction(tx_hash)  # type: ignore[arg-type]
        except TransactionNotFound:
            return False
        except Exception:
            return True  # cannot tell: assume it is live
        return True
