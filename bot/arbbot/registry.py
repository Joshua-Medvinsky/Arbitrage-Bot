"""Per-network address registry (``registry/<network>.json``). One file, one source of truth."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arbbot.chain import checksum
from arbbot.tokens import Token, TokenRegistry

REGISTRY_DIR = Path(__file__).resolve().parent / "registry"


@dataclass(frozen=True)
class DexConfig:
    name: str
    kind: str  # "uniswap_v2" | "uniswap_v3" | "aerodrome_v2"
    factory: str
    router: str
    quoter: str | None = None
    fee_tiers: tuple[int, ...] = ()
    fee_bps: int | None = None  # uniswap_v2 only


@dataclass(frozen=True)
class Registry:
    network: str
    chain_id: int
    multicall3: str
    flash_lender: str
    flash_lender_kind: str
    usd_token: str
    weth: str
    tokens: TokenRegistry
    dexes: tuple[DexConfig, ...]
    gas_price_oracle: str | None = None
    executor: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def usd(self) -> Token:
        return self.tokens.require(self.usd_token)

    @property
    def weth_token(self) -> Token:
        return self.tokens.require(self.weth)

    def dex(self, name: str) -> DexConfig:
        for d in self.dexes:
            if d.name == name:
                return d
        raise KeyError(name)


def load_registry(network: str = "base", path: Path | None = None) -> Registry:
    p = path or (REGISTRY_DIR / f"{network}.json")
    raw = json.loads(Path(p).read_text())
    return registry_from_dict(raw)


def registry_from_dict(raw: dict[str, Any]) -> Registry:
    tokens = TokenRegistry(
        Token(checksum(t["address"]), t["symbol"], int(t["decimals"]), bool(t.get("flash_loanable", True)))
        for t in raw["tokens"]
    )
    dexes = tuple(
        DexConfig(
            name=d["name"],
            kind=d["kind"],
            factory=checksum(d["factory"]),
            router=checksum(d["router"]),
            quoter=checksum(d["quoter"]) if d.get("quoter") else None,
            fee_tiers=tuple(d.get("fee_tiers", ())),
            fee_bps=d.get("fee_bps"),
        )
        for d in raw["dexes"]
    )
    return Registry(
        network=raw["network"],
        chain_id=int(raw["chain_id"]),
        multicall3=checksum(raw["multicall3"]),
        flash_lender=checksum(raw["flash_lender"]["address"]),
        flash_lender_kind=raw["flash_lender"]["kind"],
        usd_token=checksum(raw["usd_token"]),
        weth=checksum(raw["weth"]),
        tokens=tokens,
        dexes=dexes,
        gas_price_oracle=checksum(raw["gas_price_oracle"]) if raw.get("gas_price_oracle") else None,
        executor=checksum(raw["executor"]) if raw.get("executor") else None,
        extra={k: v for k, v in raw.items() if k.startswith("x_")},
    )
