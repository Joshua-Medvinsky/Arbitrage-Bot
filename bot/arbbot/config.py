"""Single source of configuration. Values come from environment variables (prefix ``ARBBOT_``) or ``.env``.

Importing this module has no side effects (no directories created, no network).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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
    model_config = SettingsConfigDict(
        env_prefix="ARBBOT_", env_file=".env", extra="ignore", populate_by_name=True
    )

    mode: Mode = "paper"
    network: Literal["base", "local"] = "base"
    #: One explicit RPC; overrides the list. ``BASE_RPC_URL`` works too, from the environment or ``.env``.
    rpc_url: str | None = Field(default=None, validation_alias=AliasChoices("ARBBOT_RPC_URL", "BASE_RPC_URL"))
    #: Ordered candidates for rpc-probe: comma-separated or a JSON list.
    rpc_urls: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_BASE_RPC_URLS),
        validation_alias=AliasChoices("ARBBOT_RPC_URLS", "BASE_RPC_URLS"),
    )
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
    #: Lower bound on the size the optimiser will consider, in USD. Real arbitrages on Base worth fractions of a
    #: cent are sized at a few dollars; a $10 floor hid them.
    min_borrow_usd: float = 1.0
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
    #: Largest single borrow the sender will sign for on a real network. Separate from ``max_borrow_usd`` (the
    #: optimiser's search bound), so the simulation default can never double as a real-funds limit.
    live_max_borrow_usd: float = 1_000.0
    #: Kill switch: no more sends once cumulative realised net PnL is at or below minus this.
    max_loss_usd: float = 25.0

    # --- fork ----------------------------------------------------------------------------------------------
    fork_block: int = DEFAULT_FORK_BLOCK

    # --- engine --------------------------------------------------------------------------------------------
    poll_interval_s: float = 1.0
    #: A log query over more blocks than this is skipped and every pool is re-evaluated instead (RPC range limits).
    max_log_range: int = 500
    #: Each log query also re-reads this many earlier blocks: behind one public URL sits a fleet of nodes, and the
    #: one that answers may not have the newest blocks yet. 25 blocks = 5 s of Base.
    log_overlap_blocks: int = 25
    #: Re-run pool discovery and re-read pool fees and the flash premium this often. 3,000 blocks = 10 min of Base.
    rediscover_blocks: int = 3_000
    #: A sent transaction the node no longer knows is given up after this many blocks, releasing its pools.
    tx_drop_blocks: int = 300

    @field_validator("rpc_urls", mode="before")
    @classmethod
    def _split_urls(cls, v: object) -> object:
        if isinstance(v, str):
            return (
                json.loads(v)
                if v.lstrip().startswith("[")
                else [u.strip() for u in v.split(",") if u.strip()]
            )
        return v

    @property
    def borrow_cap_usd(self) -> float:
        """Upper bound for the size optimiser; in live mode, never more than the sender would sign."""
        if self.mode != "live":
            return self.max_borrow_usd
        return min(self.max_borrow_usd, self.live_max_borrow_usd)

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
            "live_max_borrow_usd": self.live_max_borrow_usd,
            "max_loss_usd": self.max_loss_usd,
            "poll_interval_s": self.poll_interval_s,
        }


def load_settings(**overrides: object) -> Settings:
    """Settings from the environment and ``.env``, with explicit ``overrides`` winning."""
    return Settings(**overrides)  # type: ignore[arg-type]
