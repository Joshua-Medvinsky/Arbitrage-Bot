// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ArbExecutor} from "../../src/ArbExecutor.sol";
import {IFlashLoanSimpleReceiver} from "../../src/interfaces/IAaveV3Pool.sol";
import {IV3SwapRouter, IAerodromeRouter} from "../../src/interfaces/IDexRouters.sol";
import {TestToken} from "../../src/sim/TestToken.sol";

/// @notice Runs a list of calls while the executor is in the middle of a trade and counts those that succeed.
contract Reentrant {
    struct Attack {
        address target;
        bytes data;
    }

    Attack[] internal _attacks;
    uint256 public attempts;
    uint256 public successes;

    function addAttack(address target, bytes calldata data) external {
        _attacks.push(Attack(target, data));
    }

    function _runAttacks() internal {
        for (uint256 i; i < _attacks.length; ++i) {
            attempts++;
            (bool ok,) = _attacks[i].target.call(_attacks[i].data);
            if (ok) successes++;
        }
    }
}

/// @notice Fixed-price router that speaks all three router ABIs and can misbehave on demand. Honest by default.
contract ProbeRouter is Reentrant {
    struct Seen {
        ArbExecutor.DexKind kind;
        address tokenIn;
        address tokenOut;
        uint24 fee;
        bool stable;
        address factory;
        address recipient;
        uint256 amountIn;
        uint256 minOut;
        uint256 deadline;
        uint256 allowance;
    }

    Seen[] internal _seen;
    mapping(address => mapping(address => uint256)) public num; // out = in * num / den
    mapping(address => mapping(address => uint256)) public den;

    address public thief;
    uint256 public overPull; // extra tokenIn the router tries to take
    uint256 public pullBps = 10_000; // < 10_000: partial fill, like a V3 pool that runs out of liquidity
    uint256 public payBps = 10_000; // < 10_000: pays less than the price and ignores the caller's floor
    uint256 public stolen;

    function setPrice(address tokenIn, address tokenOut, uint256 n, uint256 d) external {
        (num[tokenIn][tokenOut], den[tokenIn][tokenOut]) = (n, d);
    }

    function misbehave(address thief_, uint256 overPull_, uint256 pullBps_, uint256 payBps_) external {
        (thief, overPull, pullBps, payBps) = (thief_, overPull_, pullBps_, payBps_);
    }

    function seen(uint256 i) external view returns (Seen memory) {
        return _seen[i];
    }

    /// @dev Uses an approval that was left behind after the trade.
    function pullLater(address token, address from) external returns (uint256 amount) {
        amount = IERC20(token).allowance(from, address(this));
        if (amount > 0) IERC20(token).transferFrom(from, thief, amount);
    }

    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 minOut,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory) {
        return _fill(
            Seen(
                ArbExecutor.DexKind.UniV2Like,
                path[0],
                path[1],
                0,
                false,
                address(0),
                to,
                amountIn,
                minOut,
                deadline,
                0
            )
        );
    }

    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 minOut,
        IAerodromeRouter.Route[] calldata r,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory) {
        return _fill(
            Seen(
                ArbExecutor.DexKind.AerodromeV2,
                r[0].from,
                r[0].to,
                0,
                r[0].stable,
                r[0].factory,
                to,
                amountIn,
                minOut,
                deadline,
                0
            )
        );
    }

    function exactInputSingle(IV3SwapRouter.ExactInputSingleParams calldata p)
        external
        payable
        returns (uint256)
    {
        return _fill(
            Seen(
                ArbExecutor.DexKind.UniV3,
                p.tokenIn,
                p.tokenOut,
                p.fee,
                false,
                address(0),
                p.recipient,
                p.amountIn,
                p.amountOutMinimum,
                0,
                0
            )
        )[1];
    }

    function _fill(Seen memory s) private returns (uint256[] memory amounts) {
        s.allowance = IERC20(s.tokenIn).allowance(msg.sender, address(this));
        _seen.push(s);
        if (overPull > 0) {
            try IERC20(s.tokenIn).transferFrom(msg.sender, thief, s.amountIn + overPull) {
                stolen += s.amountIn + overPull;
            } catch {}
        }
        uint256 used = s.amountIn * pullBps / 10_000;
        IERC20(s.tokenIn).transferFrom(msg.sender, address(this), used);
        if (overPull > 0) {
            try IERC20(s.tokenIn).transferFrom(msg.sender, thief, overPull) {
                stolen += overPull;
            } catch {}
        }
        _runAttacks();
        amounts = new uint256[](2);
        amounts[0] = s.amountIn;
        // The return value always claims the full price, whatever is really paid.
        amounts[1] = used * num[s.tokenIn][s.tokenOut] / den[s.tokenIn][s.tokenOut];
        IERC20(s.tokenOut).transfer(s.recipient, amounts[1] * payBps / 10_000);
    }
}

/// @notice Intermediate token that hands control to an attacker on every transfer (ERC-777 style).
contract HookToken is TestToken, Reentrant {
    bool internal _entered;
    bool public armed;

    constructor() TestToken("Hook", "HOOK", 18) {}

    function arm(bool on) external {
        armed = on;
    }

    function _update(address from, address to, uint256 value) internal override {
        super._update(from, to, value);
        if (armed && !_entered) {
            _entered = true;
            _runAttacks();
            _entered = false;
        }
    }
}

/// @notice Asset with a receive hook for one registered holder: calls `holder.onReceived()` after a transfer.
contract ReceiveHookToken is TestToken {
    address public hooked;

    constructor() TestToken("Hooked USD", "hUSD", 6) {}

    function setHooked(address h) external {
        hooked = h;
    }

    function _update(address from, address to, uint256 value) internal override {
        super._update(from, to, value);
        if (to == hooked && to != address(0)) NestingOwner(to).onReceived();
    }
}

/// @notice Contract owner (a smart wallet) that starts a second, smaller trade when the first profit arrives.
contract NestingOwner {
    ArbExecutor internal _executor;
    address internal _asset;
    uint256 internal _nestedAmount;
    ArbExecutor.Step[] internal _steps;

    function run(
        ArbExecutor executor,
        address asset,
        uint256 amount,
        uint256 nested,
        ArbExecutor.Step[] calldata s
    ) external {
        (_executor, _asset, _nestedAmount) = (executor, asset, nested);
        for (uint256 i; i < s.length; ++i) {
            _steps.push(s[i]);
        }
        executor.execute(asset, amount, s, 1);
    }

    function onReceived() external {
        uint256 a = _nestedAmount;
        if (a == 0) return;
        _nestedAmount = 0;
        _executor.execute(_asset, a, _steps, 1);
    }
}

/// @notice Charges `feeBps` on transfers: either taken out of what arrives, or debited from the sender on top.
contract FeeToken is TestToken {
    uint256 public immutable FEE_BPS;
    bool public immutable SENDER_PAYS;

    constructor(uint256 feeBps, bool senderPays) TestToken("Fee", "FEE", 18) {
        (FEE_BPS, SENDER_PAYS) = (feeBps, senderPays);
    }

    function _update(address from, address to, uint256 value) internal override {
        if (from == address(0) || to == address(0)) return super._update(from, to, value);
        uint256 fee = value * FEE_BPS / 10_000;
        super._update(from, to, SENDER_PAYS ? value : value - fee);
        super._update(from, address(0), fee);
    }
}

/// @notice USDT-like: no return values, and approve() refuses to change one non-zero allowance into another.
contract NoReturnToken {
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    function mint(address to, uint256 v) external {
        balanceOf[to] += v;
    }

    function approve(address s, uint256 v) external {
        require(v == 0 || allowance[msg.sender][s] == 0, "USDT: reset first");
        allowance[msg.sender][s] = v;
    }

    function transfer(address to, uint256 v) external {
        balanceOf[msg.sender] -= v;
        balanceOf[to] += v;
    }

    function transferFrom(address f, address to, uint256 v) external {
        allowance[f][msg.sender] -= v;
        balanceOf[f] -= v;
        balanceOf[to] += v;
    }
}

/// @notice CPMM-free router for tokens without return values (ProbeRouter's typed calls would revert on them).
contract RawRouter {
    uint256 public immutable NUM;
    uint256 public immutable DEN;

    constructor(uint256 n, uint256 d) {
        (NUM, DEN) = (n, d);
    }

    function swapExactTokensForTokens(uint256 amountIn, uint256, address[] calldata p, address to, uint256)
        external
        returns (uint256[] memory amounts)
    {
        amounts = new uint256[](2);
        _call(p[0], abi.encodeCall(IERC20.transferFrom, (msg.sender, address(this), amountIn)));
        _call(p[1], abi.encodeCall(IERC20.transfer, (to, amountIn * NUM / DEN)));
    }

    function _call(address t, bytes memory d) private {
        (bool ok,) = t.call(d);
        require(ok, "raw call");
    }
}

/// @notice Returns false instead of reverting when asked to transfer.
contract FalseToken is ERC20("False", "FALSE") {
    function mint(address to, uint256 v) external {
        _mint(to, v);
    }

    function transfer(address, uint256) public pure override returns (bool) {
        return false;
    }
}

/// @notice Lender that quotes one premium to the callback and then tries to pull more.
contract OverchargingLender {
    uint256 public immutable EXTRA;

    constructor(uint256 extra) {
        EXTRA = extra;
    }

    // forge-lint: disable-next-line(mixed-case-function)
    function FLASHLOAN_PREMIUM_TOTAL() external pure returns (uint128) {
        return 0;
    }

    function flashLoanSimple(address r, address asset, uint256 amount, bytes calldata params, uint16)
        external
    {
        IERC20(asset).transfer(r, amount);
        IFlashLoanSimpleReceiver(r).executeOperation(asset, amount, 0, msg.sender, params);
        IERC20(asset).transferFrom(r, address(this), amount + EXTRA);
    }
}

/// @notice Looks like a pool but never lends and never calls back.
contract SilentLender {
    // forge-lint: disable-next-line(mixed-case-function)
    function FLASHLOAN_PREMIUM_TOTAL() external pure returns (uint128) {
        return 0;
    }

    function flashLoanSimple(address, address, uint256, bytes calldata, uint16) external {}
}

/// @notice A contract that is not a lending pool but accepts any call, as WETH9 does through its fallback.
contract AcceptsAnyCall {
    fallback() external payable {}
}

contract RejectsEth {
    receive() external payable {
        revert("no");
    }
}
