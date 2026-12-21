"""Deploy the hermetic market onto a fresh local anvil chain.

Real protocol bytecode from the official npm packages (pinned in ``sim/package.json``):
  * WETH9, Uniswap V2 factory + Router02 (twice: "SushiV2" and "UniV2B", two independent V2-style DEXes)
  * Uniswap V3 factory, NonfungiblePositionManager, SwapRouter02 and QuoterV2
Our own contracts from ``contracts/out`` (forge build):
  * TestToken (USDC 6dp, DAI 18dp), SimMulticall3, SimFlashLender (Aave V3 flashLoanSimple semantics), ArbExecutor

The resulting address book is written in the same format as ``registry/base.json`` so the bot reads both the
same way.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from decimal import Decimal, getcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

from eth_typing import ChecksumAddress
from web3 import Web3
from web3.contract import Contract
from web3.types import TxReceipt, Wei

from arbbot import abis
from arbbot.abis import forge_artifact
from arbbot.config import REPO_ROOT
from sim.anvil import DEV_KEYS, Anvil

getcontext().prec = 80

NPM_ROOT = REPO_ROOT / "sim" / "node_modules" / "@uniswap"
NPM_ARTIFACTS = {
    "WETH9": "v2-periphery/build/WETH9.json",
    "UniswapV2Factory": "v2-core/build/UniswapV2Factory.json",
    "UniswapV2Router02": "v2-periphery/build/UniswapV2Router02.json",
    "UniswapV3Factory": "v3-core/artifacts/contracts/UniswapV3Factory.sol/UniswapV3Factory.json",
    "NonfungiblePositionManager": "v3-periphery/artifacts/contracts/NonfungiblePositionManager.sol/NonfungiblePositionManager.json",
    "QuoterV2": "v3-periphery/artifacts/contracts/lens/QuoterV2.sol/QuoterV2.json",
    "SwapRouter02": "swap-router-contracts/artifacts/contracts/SwapRouter02.sol/SwapRouter02.json",
}
ZERO = "0x0000000000000000000000000000000000000000"
MIN_TICK, MAX_TICK = -887272, 887272
DEADLINE = 2**40
ROLES = ("deployer", "bot", "whale", "attacker", "competitor", "lp")


def npm_artifact(name: str) -> tuple[list[dict[str, Any]], str]:
    path = NPM_ROOT / NPM_ARTIFACTS[name]
    if not path.exists():
        raise FileNotFoundError(f"{path} missing - run `npm ci --prefix sim` (make setup)")
    data = json.loads(path.read_text())
    bc = data["bytecode"]
    bc = bc["object"] if isinstance(bc, dict) else bc
    return data["abi"], bc if bc.startswith("0x") else "0x" + bc


def forge_bytecode(name: str) -> tuple[list[dict[str, Any]], str]:
    art = forge_artifact(name)
    return art["abi"], art["bytecode"]["object"]


def sqrt_price_x96(price_1_per_0: Decimal) -> int:
    """sqrtPriceX96 for a raw-unit price (token1 raw per token0 raw)."""
    frac = Fraction(price_1_per_0)
    return math.isqrt(frac.numerator * 2**192 // frac.denominator)


def created_address(receipt: TxReceipt) -> ChecksumAddress:
    """Address of the contract a deployment receipt created."""
    addr = receipt["contractAddress"]
    if addr is None:
        raise RuntimeError("receipt has no contractAddress: not a deployment")
    return Web3.to_checksum_address(addr)


@dataclass
class SimEnv:
    node: Anvil
    w3: Web3
    roles: dict[str, ChecksumAddress]
    keys: dict[str, str]
    tokens: dict[str, str]  # allowlisted symbol -> address
    decimals: dict[str, int]  # address(lower) -> decimals
    weth: str
    multicall: str
    lender: str
    executor: str
    dexes: dict[str, dict[str, str]]
    registry: dict[str, Any]
    extra_tokens: dict[str, str] = field(default_factory=dict)  # NOT allowlisted (e.g. spoofed) id -> address

    # ------------------------------------------------------------------ helpers
    def token(self, ref: str) -> str:
        if ref in self.tokens:
            return self.tokens[ref]
        if ref in self.extra_tokens:
            return self.extra_tokens[ref]
        raise KeyError(ref)

    def units(self, ref: str, amount: float | str) -> int:
        addr = self.token(ref)
        return int(Decimal(str(amount)) * 10 ** self.decimals[addr.lower()])

    def erc20(self, addr: str) -> Contract:
        return self.w3.eth.contract(address=Web3.to_checksum_address(addr), abi=abis.TEST_TOKEN)

    def balance(self, ref_or_addr: str, holder: str) -> int:
        addr = self.token(ref_or_addr) if not ref_or_addr.startswith("0x") else ref_or_addr
        return int(self.erc20(addr).functions.balanceOf(Web3.to_checksum_address(holder)).call())

    def tx(
        self, fn: Any, frm: str, wait: bool = True, priority_fee: int | None = None, gas: int | None = None
    ) -> Any:
        params: dict[str, Any] = {"from": Web3.to_checksum_address(frm)}
        if priority_fee is not None:
            base = int(self.w3.eth.get_block("latest").get("baseFeePerGas", 0) or 0)
            params["maxPriorityFeePerGas"] = priority_fee
            params["maxFeePerGas"] = base * 4 + priority_fee
        if gas is not None:
            params["gas"] = gas
        h = fn.transact(params)
        if not wait:
            return h
        r = self.w3.eth.wait_for_transaction_receipt(h, timeout=60)
        if r["status"] != 1:
            raise RuntimeError(f"tx failed: {fn.fn_name} from {frm}")
        return r

    def fund(self, ref: str, to: str, amount: int) -> None:
        addr = self.token(ref)
        if addr.lower() == self.weth.lower():
            dep = self.roles["deployer"]
            self.node.set_balance(dep, 10**30)
            weth = self.w3.eth.contract(address=Web3.to_checksum_address(addr), abi=abis.WETH9)
            h = weth.functions.deposit().transact(
                {"from": Web3.to_checksum_address(dep), "value": Wei(amount)}
            )
            self.w3.eth.wait_for_transaction_receipt(h)
            self.tx(weth.functions.transfer(Web3.to_checksum_address(to), amount), dep)
        else:
            self.tx(
                self.erc20(addr).functions.mint(Web3.to_checksum_address(to), amount), self.roles["deployer"]
            )

    def approve(self, ref: str, owner: str, spender: str, amount: int = 2**256 - 1) -> None:
        self.tx(
            self.erc20(self.token(ref)).functions.approve(Web3.to_checksum_address(spender), amount), owner
        )

    def dex_contract(self, dex: str, part: str) -> Contract:
        abi = {
            "factory_v2": abis.UNI_V2_FACTORY,
            "router_v2": abis.UNI_V2_ROUTER,
            "factory_v3": abis.UNI_V3_FACTORY,
            "router_v3": abis.SWAP_ROUTER_02,
            "npm": abis.UNI_V3_NPM,
            "quoter": abis.UNI_V3_QUOTER_V2,
        }[part]
        key = part.replace("_v2", "").replace("_v3", "")
        return self.w3.eth.contract(address=Web3.to_checksum_address(self.dexes[dex][key]), abi=abi)

    # ------------------------------------------------------------------ liquidity
    def add_v2_liquidity(
        self, dex: str, a: str, b: str, amount_a: float, amount_b: float, lp: str | None = None
    ) -> str:
        lp = lp or self.roles["lp"]
        ra, rb = self.units(a, amount_a), self.units(b, amount_b)
        self.fund(a, lp, ra)
        self.fund(b, lp, rb)
        router = self.dex_contract(dex, "router_v2")
        self.approve(a, lp, router.address)
        self.approve(b, lp, router.address)
        self.tx(router.functions.addLiquidity(self.token(a), self.token(b), ra, rb, 0, 0, lp, DEADLINE), lp)
        pair: str = (
            self.dex_contract(dex, "factory_v2").functions.getPair(self.token(a), self.token(b)).call()
        )
        return pair

    def create_v3_pool(self, dex: str, a: str, b: str, fee: int, price_b_per_a: float) -> str:
        ta, tb = self.token(a), self.token(b)
        t0, t1 = sorted([ta, tb], key=str.lower)
        d0, d1 = self.decimals[t0.lower()], self.decimals[t1.lower()]
        human = (
            Decimal(str(price_b_per_a)) if t0 == ta else 1 / Decimal(str(price_b_per_a))
        )  # token1 per token0
        raw = human * Decimal(10) ** d1 / Decimal(10) ** d0
        npm = self.dex_contract(dex, "npm")
        self.tx(
            npm.functions.createAndInitializePoolIfNecessary(t0, t1, fee, sqrt_price_x96(raw)),
            self.roles["deployer"],
        )
        pool: str = self.dex_contract(dex, "factory_v3").functions.getPool(t0, t1, fee).call()
        return pool

    def mint_v3(
        self,
        dex: str,
        a: str,
        b: str,
        fee: int,
        amount_a: float,
        amount_b: float,
        range_pct: float | None = None,
        lp: str | None = None,
    ) -> None:
        """Mint a position: full range if ``range_pct`` is None, else +-range_pct% around the current price."""
        lp = lp or self.roles["lp"]
        ta, tb = self.token(a), self.token(b)
        t0, t1 = sorted([ta, tb], key=str.lower)
        amt = {ta.lower(): self.units(a, amount_a), tb.lower(): self.units(b, amount_b)}
        a0, a1 = amt[t0.lower()], amt[t1.lower()]
        spacing = int(self.dex_contract(dex, "factory_v3").functions.feeAmountTickSpacing(fee).call())
        if range_pct is None:
            lower, upper = math.ceil(MIN_TICK / spacing) * spacing, math.floor(MAX_TICK / spacing) * spacing
        else:
            pool = self.dex_contract(dex, "factory_v3").functions.getPool(t0, t1, fee).call()
            tick = int(self.w3.eth.contract(address=pool, abi=abis.UNI_V3_POOL).functions.slot0().call()[1])
            delta = int(math.log(1 + range_pct / 100) / math.log(1.0001))
            lower = math.floor((tick - delta) / spacing) * spacing
            upper = math.ceil((tick + delta) / spacing) * spacing
        npm = self.dex_contract(dex, "npm")
        for t, amount in ((t0, a0), (t1, a1)):
            sym = self._ref(t)
            self.fund(sym, lp, amount)
            self.approve(sym, lp, npm.address)
        params = (t0, t1, fee, lower, upper, a0, a1, 0, 0, lp, DEADLINE)
        self.tx(npm.functions.mint(params), lp)

    def _ref(self, addr: str) -> str:
        for k, v in {**self.tokens, **self.extra_tokens}.items():
            if v.lower() == addr.lower():
                return k
        raise KeyError(addr)

    # ------------------------------------------------------------------ trading (actors other than the bot)
    def swap(
        self,
        dex: str,
        token_in: str,
        token_out: str,
        amount_in: float,
        actor: str = "whale",
        fee: int | None = None,
        wait: bool = True,
        priority_fee: int | None = None,
    ) -> Any:
        who = self.roles[actor]
        raw = self.units(token_in, amount_in)
        self.fund(token_in, who, raw)
        kind = self.dexes[dex]["kind"]
        if kind == "uniswap_v2":
            router = self.dex_contract(dex, "router_v2")
            self.approve(token_in, who, router.address)
            fn = router.functions.swapExactTokensForTokens(
                raw, 0, [self.token(token_in), self.token(token_out)], who, DEADLINE
            )
        else:
            router = self.dex_contract(dex, "router_v3")
            self.approve(token_in, who, router.address)
            fn = router.functions.exactInputSingle(
                (self.token(token_in), self.token(token_out), fee or 3000, who, raw, 0, 0)
            )
        return self.tx(fn, who, wait=wait, priority_fee=priority_fee, gas=600_000)

    def prepare_swap(self, dex: str, token_in: str, amount_in: float, actor: str) -> None:
        """Fund and approve ``actor`` for a later :meth:`send_swap` (call while automine is on)."""
        who = self.roles[actor]
        self.fund(token_in, who, self.units(token_in, amount_in))
        kind = self.dexes[dex]["kind"]
        router = self.dex_contract(dex, "router_v2" if kind == "uniswap_v2" else "router_v3")
        self.approve(token_in, who, router.address)
        self.node.set_balance(who, 10**22)

    def send_swap(
        self,
        dex: str,
        token_in: str,
        token_out: str,
        amount_in: float,
        actor: str,
        fee: int | None = None,
        priority_fee: int | None = None,
    ) -> str:
        """Submit a pre-approved swap without waiting for it to be mined (automine may be off)."""
        who = self.roles[actor]
        raw = self.units(token_in, amount_in)
        if self.dexes[dex]["kind"] == "uniswap_v2":
            router = self.dex_contract(dex, "router_v2")
            fn = router.functions.swapExactTokensForTokens(
                raw, 0, [self.token(token_in), self.token(token_out)], who, DEADLINE
            )
        else:
            router = self.dex_contract(dex, "router_v3")
            fn = router.functions.exactInputSingle(
                (self.token(token_in), self.token(token_out), fee or 3000, who, raw, 0, 0)
            )
        h = self.tx(
            fn,
            who,
            wait=False,
            priority_fee=priority_fee if priority_fee is not None else 1_000_000,
            gas=600_000,
        )
        return "0x" + bytes(h).hex()


def deploy_environment(node: Anvil, premium_bps: int = 5, registry_out: Path | None = None) -> SimEnv:
    w3 = node.w3
    accounts = [Web3.to_checksum_address(a) for a in w3.eth.accounts]
    roles = dict(zip(ROLES, accounts, strict=False))
    keys = dict(zip(ROLES, DEV_KEYS, strict=False))
    dep = roles["deployer"]
    node.set_balance(dep, 10**30)

    def deploy(abi: list[dict[str, Any]], bytecode: str, *args: Any) -> str:
        h = w3.eth.contract(abi=abi, bytecode=bytecode).constructor(*args).transact({"from": dep})
        r = w3.eth.wait_for_transaction_receipt(h)
        assert r["status"] == 1 and r["contractAddress"], "deployment failed"
        return Web3.to_checksum_address(r["contractAddress"])

    weth = deploy(*npm_artifact("WETH9"))
    tt_abi, tt_bc = forge_bytecode("TestToken")
    usdc = deploy(tt_abi, tt_bc, "USD Coin", "USDC", 6)
    dai = deploy(tt_abi, tt_bc, "Dai Stablecoin", "DAI", 18)
    multicall = deploy(*forge_bytecode("SimMulticall3"))
    lender = deploy(*forge_bytecode("SimFlashLender"), premium_bps)

    dexes: dict[str, dict[str, str]] = {}
    for name in ("SushiV2", "UniV2B"):
        f_abi, f_bc = npm_artifact("UniswapV2Factory")
        factory = deploy(f_abi, f_bc, dep)
        router = deploy(*npm_artifact("UniswapV2Router02"), factory, weth)
        dexes[name] = {"kind": "uniswap_v2", "factory": factory, "router": router}
    v3f = deploy(*npm_artifact("UniswapV3Factory"))
    npm = deploy(*npm_artifact("NonfungiblePositionManager"), v3f, weth, ZERO)
    router02 = deploy(*npm_artifact("SwapRouter02"), dexes["SushiV2"]["factory"], v3f, npm, weth)
    quoter = deploy(*npm_artifact("QuoterV2"), v3f, weth)
    dexes["UniswapV3"] = {
        "kind": "uniswap_v3",
        "factory": v3f,
        "router": router02,
        "quoter": quoter,
        "npm": npm,
    }

    executor = deploy(*forge_bytecode("ArbExecutor"), lender, roles["bot"], ZERO)

    registry = {
        "network": "local",
        "chain_id": 31337,
        "multicall3": multicall,
        "flash_lender": {"kind": "aave_v3_simple", "address": lender},
        "usd_token": usdc,
        "weth": weth,
        "executor": executor,
        "tokens": [
            {"symbol": "WETH", "address": weth, "decimals": 18},
            {"symbol": "USDC", "address": usdc, "decimals": 6},
            {"symbol": "DAI", "address": dai, "decimals": 18},
        ],
        "dexes": [
            {
                "name": "SushiV2",
                "kind": "uniswap_v2",
                "factory": dexes["SushiV2"]["factory"],
                "router": dexes["SushiV2"]["router"],
                "fee_bps": 30,
            },
            {
                "name": "UniV2B",
                "kind": "uniswap_v2",
                "factory": dexes["UniV2B"]["factory"],
                "router": dexes["UniV2B"]["router"],
                "fee_bps": 30,
            },
            {
                "name": "UniswapV3",
                "kind": "uniswap_v3",
                "factory": v3f,
                "router": router02,
                "quoter": quoter,
                "fee_tiers": [500, 3000, 10000],
            },
        ],
    }
    env = SimEnv(
        node=node,
        w3=w3,
        roles=roles,
        keys=keys,
        tokens={"WETH": weth, "USDC": usdc, "DAI": dai},
        decimals={weth.lower(): 18, usdc.lower(): 6, dai.lower(): 18},
        weth=weth,
        multicall=multicall,
        lender=lender,
        executor=executor,
        dexes=dexes,
        registry=registry,
    )
    # Lender liquidity (what Aave's reserves would hold)
    env.fund("USDC", lender, env.units("USDC", 50_000_000))
    env.fund("DAI", lender, env.units("DAI", 50_000_000))
    env.fund("WETH", lender, env.units("WETH", 20_000))
    if registry_out is not None:
        registry_out.parent.mkdir(parents=True, exist_ok=True)
        registry_out.write_text(json.dumps(registry, indent=2))
    return env


def deploy_extra_token(env: SimEnv, ref: str, name: str, symbol: str, decimals: int) -> str:
    """Deploy a token that is NOT in the allowlist (e.g. a spoofed 'USDC')."""
    abi, bc = forge_bytecode("TestToken")
    h = (
        env.w3.eth.contract(abi=abi, bytecode=bc)
        .constructor(name, symbol, decimals)
        .transact({"from": env.roles["deployer"]})
    )
    addr = created_address(env.w3.eth.wait_for_transaction_receipt(h))
    env.extra_tokens[ref] = addr
    env.decimals[addr.lower()] = decimals
    return addr
