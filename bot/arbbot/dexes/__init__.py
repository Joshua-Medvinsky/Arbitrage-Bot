"""DEX adapters keyed by registry ``kind``."""

from __future__ import annotations

from arbbot.chain import Chain
from arbbot.dexes.aerodrome import AerodromeAdapter
from arbbot.dexes.base import DexAdapter, DexKind, Pool, StepTuple
from arbbot.dexes.uniswap_v2 import UniswapV2Adapter
from arbbot.dexes.uniswap_v3 import UniswapV3Adapter
from arbbot.registry import DexConfig

ADAPTERS: dict[str, type[DexAdapter]] = {
    "uniswap_v2": UniswapV2Adapter,
    "uniswap_v3": UniswapV3Adapter,
    "aerodrome_v2": AerodromeAdapter,
}


def make_adapter(cfg: DexConfig, chain: Chain) -> DexAdapter:
    return ADAPTERS[cfg.kind](cfg, chain)


__all__ = ["ADAPTERS", "DexAdapter", "DexKind", "Pool", "StepTuple", "make_adapter"]
