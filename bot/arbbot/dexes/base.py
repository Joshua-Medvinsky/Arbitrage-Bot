"""Common pool model and adapter interface shared by every DEX integration."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from arbbot.chain import Call, Chain
from arbbot.registry import DexConfig
from arbbot.tokens import token_key


class DexKind(IntEnum):
    """Must match ``ArbExecutor.DexKind`` ordering."""

    UNI_V2_LIKE = 0
    UNI_V3 = 1
    AERODROME_V2 = 2


#: ArbExecutor.Step as a tuple: (kind, router, tokenIn, tokenOut, fee, stable, factory, minAmountOut)
StepTuple = tuple[int, str, str, str, int, bool, str, int]
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


@dataclass
class Pool:
    dex: str
    kind: str
    address: str
    token0: str
    token1: str
    fee: int  # v2/aero: basis points; v3: hundredths of a bip (pips), e.g. 3000 = 0.30%
    stable: bool = False
    reserve0: int = 0
    reserve1: int = 0
    sqrt_price_x96: int = 0
    liquidity: int = 0
    tick: int = 0
    state_block: int = 0
    decimals0: int = 18
    decimals1: int = 18
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.address.lower()

    @property
    def pair_key(self) -> tuple[str, str]:
        a, b = token_key(self.token0), token_key(self.token1)
        return (a, b) if a < b else (b, a)

    def other(self, token: str) -> str:
        t = token.lower()
        if t == self.token0.lower():
            return self.token1
        if t == self.token1.lower():
            return self.token0
        raise ValueError(f"{token} not in pool {self.address}")

    def is_token0(self, token: str) -> bool:
        return token.lower() == self.token0.lower()

    @property
    def fee_fraction(self) -> float:
        return self.fee / 1_000_000 if self.kind == "uniswap_v3" else self.fee / 10_000

    def virtual_reserves(self) -> tuple[int, int]:
        """Reserves (raw units) of an equivalent constant-product pool at the current price."""
        if self.kind == "uniswap_v3":
            if self.sqrt_price_x96 == 0:
                return (0, 0)
            return (
                self.liquidity * 2**96 // self.sqrt_price_x96,
                self.liquidity * self.sqrt_price_x96 // 2**96,
            )
        return (self.reserve0, self.reserve1)

    def reserve_of(self, token: str) -> int:
        r0, r1 = self.virtual_reserves()
        return r0 if self.is_token0(token) else r1

    @property
    def label(self) -> str:
        fee = f"{self.fee / 10_000:.2f}%" if self.kind == "uniswap_v3" else f"{self.fee / 100:.2f}%"
        flavour = " stable" if self.stable else ""
        return f"{self.dex}{flavour} {fee}"


class DexAdapter(ABC):
    kind: str
    dex_kind: DexKind
    #: rough gas per swap step, used only for the cheap pre-filter (real gas comes from eth_estimateGas)
    step_gas: int = 120_000

    def __init__(self, cfg: DexConfig, chain: Chain) -> None:
        self.cfg = cfg
        self.chain = chain

    @property
    def name(self) -> str:
        return self.cfg.name

    # ---------------------------------------------------------------- discovery
    @abstractmethod
    def discovery_calls(self, token_a: str, token_b: str) -> list[tuple[Call, dict[str, Any]]]:
        """Calls that return the pool address(es) for an unordered token pair, with per-call metadata."""

    @abstractmethod
    def make_pool(self, address: str, token0: str, token1: str, meta: dict[str, Any]) -> Pool: ...

    def fee_calls(self, pool: Pool) -> list[Call]:
        """Extra calls to resolve a pool's fee after discovery (Aerodrome)."""
        return []

    def apply_fee(self, pool: Pool, results: Sequence[tuple[bool, Any]]) -> None:
        return None

    @abstractmethod
    def creation_event_topic(self) -> str | None: ...

    @abstractmethod
    def decode_creation_log(self, log: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]] | None:
        """(pool, token0, token1, meta) from a factory pool-creation log."""

    # ---------------------------------------------------------------- state
    @abstractmethod
    def state_calls(self, pool: Pool) -> list[Call]: ...

    @abstractmethod
    def apply_state(self, pool: Pool, results: Sequence[tuple[bool, Any]], block: int) -> None: ...

    @abstractmethod
    def change_topics(self) -> list[str]:
        """Event topics that mean the pool's price/liquidity changed."""

    # ---------------------------------------------------------------- pricing
    @abstractmethod
    def marginal_rate(self, pool: Pool, token_in: str) -> float:
        """d(amountOut)/d(amountIn) at zero size, in raw units, fee included."""

    def quote_local(self, pool: Pool, token_in: str, amount_in: int) -> int | None:
        """Exact output computed from cached state, or None if this pool must be quoted on-chain."""
        return None

    def quote_call(self, pool: Pool, token_in: str, amount_in: int) -> Call:
        raise NotImplementedError

    def decode_quote(self, value: Any) -> int:
        return int(value)

    @abstractmethod
    def has_liquidity(self, pool: Pool) -> bool: ...

    # ---------------------------------------------------------------- execution
    @abstractmethod
    def step(self, pool: Pool, token_in: str, min_out: int) -> StepTuple: ...
