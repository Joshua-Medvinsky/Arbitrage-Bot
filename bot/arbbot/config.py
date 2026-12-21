"""Single source of configuration. Values come from environment variables (prefix ``ARBBOT_``) or ``.env``.

Importing this module has no side effects (no directories created, no network).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Free public Base RPC endpoints, probed 2026-12-20 (archive state + survived an anvil fork session).
DEFAULT_BASE_RPC_URLS: tuple[str, ...] = (
    "https://mainnet.base.org",
    "https://gateway.tenderly.co/public/base",
    "https://base-mainnet.public.blastapi.io",
    "https://rpc.baseazul.dev",
    "https://base.drpc.org",
)

#: Chain id every locally-run anvil (hermetic AND fork) is started with. Transactions are always signed with
#: this id, so even if a misconfigured RPC pointed at a real network, the signature would be invalid there.
LOCAL_CHAIN_ID = 31337
BASE_CHAIN_ID = 8453

#: Exact phrase required in ``ARBBOT_LIVE`` to allow signing for a real network. Never set in this repo.
LIVE_OPT_IN_PHRASE = "I_ACCEPT_REAL_FUNDS_RISK"

#: Block the Base fork tests pin to (archive state is served by every default endpoint).
DEFAULT_FORK_BLOCK = 73_190_000

Mode = Literal["scenario", "fork", "paper", "live"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARBBOT_", env_file=".env", extra="ignore")

    mode: Mode = "paper"
    network: Literal["base", "local"] = "base"
    #: Explicit RPC. ``BASE_RPC_URL`` (no prefix) is also honoured, see :func:`load_settings`.
    rpc_url: str | None = None
    rpc_urls: list[str] = Field(default_factory=lambda: list(DEFAULT_BASE_RPC_URLS))
    registry_path: Path | None = None
    db_path: Path = REPO_ROOT / "data" / "arbbot.sqlite"

    # --- signing (local anvil dev keys only in this repo) -----------------------------------------------
    private_key: SecretStr | None = None
    executor_address: str | None = None
    live: str | None = None  # must equal LIVE_OPT_IN_PHRASE to allow real-network signing

    # --- strategy ------------------------------------------------------------------------------------------
    #: Extra profit (USD) required on top of every cost before a trade is attempted.
    min_profit_usd: float = 0.0
    #: Upper bound on the flash-loan size, in USD.
    max_borrow_usd: float = 250_000.0
    #: Lower bound on the size the optimiser will consider, in USD.
    min_borrow_usd: float = 10.0
    #: Per-step minAmountOut = quote * (1 - step_slippage_bps / 1e4). The minProfit check is the real guard.
    step_slippage_bps: int = 100
    #: Ignore pools whose shallower side is worth less than this (USD).
    min_pool_liquidity_usd: float = 1_000.0

    # --- gas -----------------------------------------------------------------------------------------------
    priority_fee_wei: int = 1_000_000  # 0.001 gwei, typical on Base
    #: Used only when the chain has no OP-stack GasPriceOracle (hermetic anvil). Wei per transaction.
    fallback_l1_fee_wei: int = 20_000_000_000  # 2e10 wei = 0.00000002 ETH
    gas_limit_multiplier: float = 1.25

    # --- live-mode caps (inactive unless ``live`` opt-in is set) -------------------------------------------
    max_loss_usd: float = 25.0

    # --- fork ----------------------------------------------------------------------------------------------
    fork_block: int = DEFAULT_FORK_BLOCK

    # --- engine --------------------------------------------------------------------------------------------
    poll_interval_s: float = 1.0

    def public_view(self) -> dict[str, object]:
        """Settings safe to show in the dashboard: no key, no RPC URLs (they can embed API keys)."""
        return {
            "mode": self.mode,
            "network": self.network,
            "live_enabled": self.mode == "live" and self.live == LIVE_OPT_IN_PHRASE,
            "min_profit_usd": self.min_profit_usd,
            "max_borrow_usd": self.max_borrow_usd,
            "min_borrow_usd": self.min_borrow_usd,
            "step_slippage_bps": self.step_slippage_bps,
            "min_pool_liquidity_usd": self.min_pool_liquidity_usd,
            "priority_fee_wei": self.priority_fee_wei,
            "gas_limit_multiplier": self.gas_limit_multiplier,
            "max_loss_usd": self.max_loss_usd,
            "poll_interval_s": self.poll_interval_s,
        }


def load_settings(**overrides: object) -> Settings:
    """Build settings, honouring the conventional un-prefixed ``BASE_RPC_URL`` as well."""
    import os

    settings = Settings(**overrides)  # type: ignore[arg-type]
    if settings.rpc_url is None and os.environ.get("BASE_RPC_URL"):
        settings.rpc_url = os.environ["BASE_RPC_URL"]
    return settings
