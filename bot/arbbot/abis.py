"""Minimal hand-written ABIs for every external contract the bot talks to, plus the forge artifact loader."""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path
from typing import Any

from arbbot.config import REPO_ROOT

ABI = list[dict[str, Any]]


def _p(typ: str, name: str = "", components: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": typ, "name": name}
    if components is not None:
        out["components"] = components
    return out


def fn(
    name: str, inputs: list[dict[str, Any]], outputs: list[dict[str, Any]], mut: str = "view"
) -> dict[str, Any]:
    return {"type": "function", "name": name, "inputs": inputs, "outputs": outputs, "stateMutability": mut}


def ev(name: str, inputs: list[tuple[str, str, bool]]) -> dict[str, Any]:
    return {
        "type": "event",
        "name": name,
        "anonymous": False,
        "inputs": [{"type": t, "name": n, "indexed": i} for t, n, i in inputs],
    }


ERC20: ABI = [
    fn("decimals", [], [_p("uint8")]),
    fn("symbol", [], [_p("string")]),
    fn("balanceOf", [_p("address", "a")], [_p("uint256")]),
    fn("approve", [_p("address", "s"), _p("uint256", "v")], [_p("bool")], "nonpayable"),
    fn("transfer", [_p("address", "to"), _p("uint256", "v")], [_p("bool")], "nonpayable"),
    fn("allowance", [_p("address", "o"), _p("address", "s")], [_p("uint256")]),
    fn("totalSupply", [], [_p("uint256")]),
]

WETH9: ABI = [*ERC20, fn("deposit", [], [], "payable")]

TEST_TOKEN: ABI = [*ERC20, fn("mint", [_p("address", "to"), _p("uint256", "a")], [], "nonpayable")]

MULTICALL3: ABI = [
    fn(
        "aggregate3",
        [
            _p(
                "tuple[]",
                "calls",
                [_p("address", "target"), _p("bool", "allowFailure"), _p("bytes", "callData")],
            )
        ],
        [_p("tuple[]", "returnData", [_p("bool", "success"), _p("bytes", "returnData")])],
        "payable",
    ),
    fn("getBasefee", [], [_p("uint256")]),
]

UNI_V2_FACTORY: ABI = [
    fn("getPair", [_p("address", "a"), _p("address", "b")], [_p("address")]),
    fn("allPairsLength", [], [_p("uint256")]),
    fn("createPair", [_p("address", "a"), _p("address", "b")], [_p("address")], "nonpayable"),
    ev(
        "PairCreated",
        [
            ("address", "token0", True),
            ("address", "token1", True),
            ("address", "pair", False),
            ("uint256", "n", False),
        ],
    ),
]

UNI_V2_PAIR: ABI = [
    fn("getReserves", [], [_p("uint112", "r0"), _p("uint112", "r1"), _p("uint32", "ts")]),
    fn("token0", [], [_p("address")]),
    fn("token1", [], [_p("address")]),
    fn("factory", [], [_p("address")]),
    ev("Sync", [("uint112", "reserve0", False), ("uint112", "reserve1", False)]),
]

UNI_V2_ROUTER: ABI = [
    fn("factory", [], [_p("address")]),
    fn("WETH", [], [_p("address")]),
    fn("getAmountsOut", [_p("uint256", "amountIn"), _p("address[]", "path")], [_p("uint256[]")]),
    fn(
        "addLiquidity",
        [
            _p("address", "tokenA"),
            _p("address", "tokenB"),
            _p("uint256", "aDesired"),
            _p("uint256", "bDesired"),
            _p("uint256", "aMin"),
            _p("uint256", "bMin"),
            _p("address", "to"),
            _p("uint256", "deadline"),
        ],
        [_p("uint256"), _p("uint256"), _p("uint256")],
        "nonpayable",
    ),
    fn(
        "swapExactTokensForTokens",
        [
            _p("uint256", "amountIn"),
            _p("uint256", "amountOutMin"),
            _p("address[]", "path"),
            _p("address", "to"),
            _p("uint256", "deadline"),
        ],
        [_p("uint256[]")],
        "nonpayable",
    ),
]

UNI_V3_FACTORY: ABI = [
    fn("getPool", [_p("address", "a"), _p("address", "b"), _p("uint24", "fee")], [_p("address")]),
    fn(
        "createPool",
        [_p("address", "a"), _p("address", "b"), _p("uint24", "fee")],
        [_p("address")],
        "nonpayable",
    ),
    fn("feeAmountTickSpacing", [_p("uint24", "fee")], [_p("int24")]),
    ev(
        "PoolCreated",
        [
            ("address", "token0", True),
            ("address", "token1", True),
            ("uint24", "fee", True),
            ("int24", "tickSpacing", False),
            ("address", "pool", False),
        ],
    ),
]

UNI_V3_POOL: ABI = [
    fn(
        "slot0",
        [],
        [
            _p("uint160", "sqrtPriceX96"),
            _p("int24", "tick"),
            _p("uint16", "observationIndex"),
            _p("uint16", "observationCardinality"),
            _p("uint16", "observationCardinalityNext"),
            _p("uint8", "feeProtocol"),
            _p("bool", "unlocked"),
        ],
    ),
    fn("liquidity", [], [_p("uint128")]),
    fn("token0", [], [_p("address")]),
    fn("token1", [], [_p("address")]),
    fn("fee", [], [_p("uint24")]),
    fn("factory", [], [_p("address")]),
    ev(
        "Swap",
        [
            ("address", "sender", True),
            ("address", "recipient", True),
            ("int256", "amount0", False),
            ("int256", "amount1", False),
            ("uint160", "sqrtPriceX96", False),
            ("uint128", "liquidity", False),
            ("int24", "tick", False),
        ],
    ),
]

UNI_V3_QUOTER_V2: ABI = [
    fn(
        "quoteExactInputSingle",
        [
            _p(
                "tuple",
                "params",
                [
                    _p("address", "tokenIn"),
                    _p("address", "tokenOut"),
                    _p("uint256", "amountIn"),
                    _p("uint24", "fee"),
                    _p("uint160", "sqrtPriceLimitX96"),
                ],
            )
        ],
        [
            _p("uint256", "amountOut"),
            _p("uint160", "sqrtPriceX96After"),
            _p("uint32", "ticksCrossed"),
            _p("uint256", "gasEstimate"),
        ],
        "nonpayable",
    ),
    fn("factory", [], [_p("address")]),
]

SWAP_ROUTER_02: ABI = [
    fn("factory", [], [_p("address")]),
    fn("factoryV2", [], [_p("address")]),
    fn("WETH9", [], [_p("address")]),
    fn(
        "exactInputSingle",
        [
            _p(
                "tuple",
                "params",
                [
                    _p("address", "tokenIn"),
                    _p("address", "tokenOut"),
                    _p("uint24", "fee"),
                    _p("address", "recipient"),
                    _p("uint256", "amountIn"),
                    _p("uint256", "amountOutMinimum"),
                    _p("uint160", "sqrtPriceLimitX96"),
                ],
            )
        ],
        [_p("uint256", "amountOut")],
        "payable",
    ),
]

UNI_V3_NPM: ABI = [
    fn(
        "createAndInitializePoolIfNecessary",
        [
            _p("address", "token0"),
            _p("address", "token1"),
            _p("uint24", "fee"),
            _p("uint160", "sqrtPriceX96"),
        ],
        [_p("address", "pool")],
        "payable",
    ),
    fn(
        "mint",
        [
            _p(
                "tuple",
                "params",
                [
                    _p("address", "token0"),
                    _p("address", "token1"),
                    _p("uint24", "fee"),
                    _p("int24", "tickLower"),
                    _p("int24", "tickUpper"),
                    _p("uint256", "amount0Desired"),
                    _p("uint256", "amount1Desired"),
                    _p("uint256", "amount0Min"),
                    _p("uint256", "amount1Min"),
                    _p("address", "recipient"),
                    _p("uint256", "deadline"),
                ],
            )
        ],
        [
            _p("uint256", "tokenId"),
            _p("uint128", "liquidity"),
            _p("uint256", "amount0"),
            _p("uint256", "amount1"),
        ],
        "payable",
    ),
]

AERO_FACTORY: ABI = [
    fn("getPool", [_p("address", "a"), _p("address", "b"), _p("bool", "stable")], [_p("address")]),
    fn("getFee", [_p("address", "pool"), _p("bool", "stable")], [_p("uint256")]),
    fn("isPool", [_p("address", "pool")], [_p("bool")]),
    ev(
        "PoolCreated",
        [
            ("address", "token0", True),
            ("address", "token1", True),
            ("bool", "stable", True),
            ("address", "pool", False),
            ("uint256", "n", False),
        ],
    ),
]

AERO_POOL: ABI = [
    fn("getReserves", [], [_p("uint256", "r0"), _p("uint256", "r1"), _p("uint256", "ts")]),
    fn("getAmountOut", [_p("uint256", "amountIn"), _p("address", "tokenIn")], [_p("uint256")]),
    fn("token0", [], [_p("address")]),
    fn("token1", [], [_p("address")]),
    fn("stable", [], [_p("bool")]),
    fn("factory", [], [_p("address")]),
    ev("Sync", [("uint256", "reserve0", False), ("uint256", "reserve1", False)]),
]

AERO_ROUTER: ABI = [
    fn("defaultFactory", [], [_p("address")]),
    fn("weth", [], [_p("address")]),
    fn(
        "swapExactTokensForTokens",
        [
            _p("uint256", "amountIn"),
            _p("uint256", "amountOutMin"),
            _p(
                "tuple[]",
                "routes",
                [_p("address", "from"), _p("address", "to"), _p("bool", "stable"), _p("address", "factory")],
            ),
            _p("address", "to"),
            _p("uint256", "deadline"),
        ],
        [_p("uint256[]")],
        "nonpayable",
    ),
]

AAVE_POOL: ABI = [
    fn("FLASHLOAN_PREMIUM_TOTAL", [], [_p("uint128")]),
    fn("ADDRESSES_PROVIDER", [], [_p("address")]),
]

GAS_PRICE_ORACLE: ABI = [
    fn("getL1Fee", [_p("bytes", "data")], [_p("uint256")]),
    fn("isEcotone", [], [_p("bool")]),
]


@cache
def forge_artifact(contract: str, source: str | None = None, out_dir: Path | None = None) -> dict[str, Any]:
    """Load ``contracts/out/<Source>.sol/<Contract>.json`` (built by ``forge build``)."""
    base = out_dir or (REPO_ROOT / "contracts" / "out")
    path = base / f"{source or contract}.sol" / f"{contract}.json"
    if not path.exists():
        raise FileNotFoundError(f"{path} missing - run `make contracts` (forge build) first")
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def executor_abi() -> ABI:
    abi: ABI = forge_artifact("ArbExecutor")["abi"]
    return abi
