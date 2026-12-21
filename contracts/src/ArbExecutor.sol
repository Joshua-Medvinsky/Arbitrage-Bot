// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {Ownable, Ownable2Step} from "@openzeppelin/contracts/access/Ownable2Step.sol";
import {ReentrancyGuardTransient} from "@openzeppelin/contracts/utils/ReentrancyGuardTransient.sol";
import {IAaveV3Pool, IFlashLoanSimpleReceiver} from "./interfaces/IAaveV3Pool.sol";
import {IUniswapV2Router02, IV3SwapRouter, IAerodromeRouter} from "./interfaces/IDexRouters.sol";

/// @title ArbExecutor
/// @notice Borrows `asset` with an Aave V3 simple flash loan, runs a cyclic swap route that starts and ends
///         in `asset`, repays the loan plus premium and sends the profit to the owner. The whole transaction
///         reverts unless the profit is at least `minProfit`, so a losing trade costs gas only.
/// @dev    Security model:
///         - Only the owner can start an arbitrage (`execute`).
///         - The flash-loan callback only accepts calls from the configured Aave pool AND only for loans this
///           contract initiated itself (`initiator == address(this)`). A third party that names this contract
///           as the receiver of its own flash loan is rejected, so it cannot make us run attacker-chosen routes
///           or pay the premium out of our balance.
///         - Every swap gets an exact-amount approval that is reset to zero afterwards, and its output is
///           measured by balance delta rather than trusted from the router's return value.
contract ArbExecutor is IFlashLoanSimpleReceiver, Ownable2Step, ReentrancyGuardTransient {
    using SafeERC20 for IERC20;

    enum DexKind {
        UniV2Like,
        UniV3,
        AerodromeV2
    }

    /// @param kind         Which router interface to call.
    /// @param router       Router address (UniswapV2Router02 / SwapRouter02 / Aerodrome Router).
    /// @param tokenIn      Token sold in this step.
    /// @param tokenOut     Token bought in this step.
    /// @param fee          Uniswap V3 fee tier (ignored otherwise).
    /// @param stable       Aerodrome stable-pool flag (ignored otherwise).
    /// @param factory      Aerodrome pool factory (ignored otherwise).
    /// @param minAmountOut Per-step slippage floor.
    struct Step {
        DexKind kind;
        address router;
        address tokenIn;
        address tokenOut;
        uint24 fee;
        bool stable;
        address factory;
        uint256 minAmountOut;
    }

    IAaveV3Pool public immutable AAVE_POOL;

    /// @notice Hot key that may call `execute`. It cannot rescue, and profit always goes to the owner.
    address public operator;

    /// @dev Premium of the loan currently being executed, reported in the event.
    uint256 private transient _premium;

    error UnauthorizedLender(address caller);
    error UnauthorizedInitiator(address initiator);
    error InvalidRoute();
    error ZeroAmount();
    error StepOutputTooLow(uint256 stepIndex, uint256 amountOut, uint256 minAmountOut);
    error InsufficientProfit(uint256 actual, uint256 minimum);
    error EthTransferFailed();
    error ZeroAddress();
    error RenounceDisabled();
    error InputNotFullySpent(uint256 stepIndex, uint256 spent, uint256 amountIn);

    event ArbExecuted(
        address indexed asset, uint256 amount, uint256 premium, uint256 profit, address indexed recipient
    );
    event OperatorChanged(address indexed previousOperator, address indexed newOperator);
    event Rescued(address indexed token, address indexed to, uint256 amount);

    /// @param aavePool        Aave V3 pool to borrow from.
    /// @param initialOwner    Receives all profit, can rescue funds and replace the operator. Keep this key cold.
    /// @param initialOperator Hot key the bot signs with (zero: only the owner may trade).
    constructor(address aavePool, address initialOwner, address initialOperator) Ownable(initialOwner) {
        AAVE_POOL = IAaveV3Pool(aavePool);
        AAVE_POOL.FLASHLOAN_PREMIUM_TOTAL(); // reverts if this is not a lending pool
        operator = initialOperator;
        emit OperatorChanged(address(0), initialOperator);
    }

    /// @notice Replace or, with the zero address, revoke the hot key.
    function setOperator(address newOperator) external onlyOwner {
        emit OperatorChanged(operator, newOperator);
        operator = newOperator;
    }

    /// @dev Without an owner nothing could be rescued any more.
    function renounceOwnership() public view override onlyOwner {
        revert RenounceDisabled();
    }

    /// @notice Flash-borrow `amount` of `asset`, run `steps`, repay, and send at least `minProfit` to the owner.
    /// @return profit Amount of `asset` sent to the owner.
    function execute(address asset, uint256 amount, Step[] calldata steps, uint256 minProfit)
        external
        nonReentrant
        returns (uint256 profit)
    {
        if (msg.sender != operator && msg.sender != owner()) {
            revert OwnableUnauthorizedAccount(msg.sender);
        }
        if (amount == 0) revert ZeroAmount();
        _validateRoute(asset, steps);

        uint256 balanceBefore = IERC20(asset).balanceOf(address(this));
        AAVE_POOL.flashLoanSimple(
            address(this), asset, amount, abi.encode(steps, minProfit, balanceBefore), 0
        );

        _requireProfit(asset, balanceBefore, minProfit);
        profit = IERC20(asset).balanceOf(address(this)) - balanceBefore;
        address recipient = owner();
        if (profit > 0) IERC20(asset).safeTransfer(recipient, profit);
        emit ArbExecuted(asset, amount, _premium, profit, recipient);
    }

    /// @inheritdoc IFlashLoanSimpleReceiver
    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata params
    ) external override returns (bool) {
        if (msg.sender != address(AAVE_POOL)) revert UnauthorizedLender(msg.sender);
        if (initiator != address(this)) revert UnauthorizedInitiator(initiator);

        (Step[] memory steps, uint256 minProfit, uint256 balanceBefore) =
            abi.decode(params, (Step[], uint256, uint256));

        uint256 running = amount;
        for (uint256 i = 0; i < steps.length; ++i) {
            running = _swap(i, steps[i], running);
        }

        uint256 owed = amount + premium;
        _requireProfit(asset, owed + balanceBefore, minProfit);

        _premium = premium;
        IERC20(asset).forceApprove(address(AAVE_POOL), owed);
        return true;
    }

    /// @notice Withdraw any ERC20 held by this contract.
    function rescue(address token, address to, uint256 amount) external onlyOwner {
        if (to == address(0)) revert ZeroAddress();
        IERC20(token).safeTransfer(to, amount);
        emit Rescued(token, to, amount);
    }

    /// @notice Withdraw ETH held by this contract (e.g. sent by mistake via selfdestruct).
    function rescueEth(address payable to, uint256 amount) external onlyOwner {
        if (to == address(0)) revert ZeroAddress();
        (bool ok,) = to.call{value: amount}("");
        if (!ok) revert EthTransferFailed();
        emit Rescued(address(0), to, amount);
    }

    /// @dev Reverts unless this contract holds at least `floor + minProfit` of `asset`.
    function _requireProfit(address asset, uint256 floor, uint256 minProfit) private view {
        uint256 balance = IERC20(asset).balanceOf(address(this));
        if (balance < floor || balance - floor < minProfit) {
            revert InsufficientProfit(balance > floor ? balance - floor : 0, minProfit);
        }
    }

    function _validateRoute(address asset, Step[] calldata steps) private pure {
        uint256 n = steps.length;
        if (n < 2) revert InvalidRoute();
        if (steps[0].tokenIn != asset || steps[n - 1].tokenOut != asset) revert InvalidRoute();
        for (uint256 i = 0; i < n; ++i) {
            if (steps[i].router == address(0) || steps[i].tokenIn == steps[i].tokenOut) {
                revert InvalidRoute();
            }
            if (i > 0 && steps[i].tokenIn != steps[i - 1].tokenOut) revert InvalidRoute();
        }
    }

    function _swap(uint256 index, Step memory s, uint256 amountIn) private returns (uint256 amountOut) {
        IERC20 tokenIn = IERC20(s.tokenIn);
        IERC20 tokenOut = IERC20(s.tokenOut);
        uint256 inBefore = tokenIn.balanceOf(address(this));
        uint256 outBefore = tokenOut.balanceOf(address(this));
        tokenIn.forceApprove(s.router, amountIn);

        if (s.kind == DexKind.UniV2Like) {
            address[] memory path = new address[](2);
            path[0] = s.tokenIn;
            path[1] = s.tokenOut;
            IUniswapV2Router02(s.router)
                .swapExactTokensForTokens(amountIn, s.minAmountOut, path, address(this), block.timestamp);
        } else if (s.kind == DexKind.UniV3) {
            IV3SwapRouter(s.router)
                .exactInputSingle(
                    IV3SwapRouter.ExactInputSingleParams({
                        tokenIn: s.tokenIn,
                        tokenOut: s.tokenOut,
                        fee: s.fee,
                        recipient: address(this),
                        amountIn: amountIn,
                        amountOutMinimum: s.minAmountOut,
                        sqrtPriceLimitX96: 0
                    })
                );
        } else {
            IAerodromeRouter.Route[] memory routes = new IAerodromeRouter.Route[](1);
            routes[0] = IAerodromeRouter.Route({
                from: s.tokenIn, to: s.tokenOut, stable: s.stable, factory: s.factory
            });
            IAerodromeRouter(s.router)
                .swapExactTokensForTokens(amountIn, s.minAmountOut, routes, address(this), block.timestamp);
        }

        tokenIn.forceApprove(s.router, 0);
        // Leftovers of the borrowed asset (step 0) count towards repayment; any other leftover would be stranded.
        uint256 spent = inBefore - tokenIn.balanceOf(address(this));
        if (index > 0 && spent != amountIn) revert InputNotFullySpent(index, spent, amountIn);
        amountOut = tokenOut.balanceOf(address(this)) - outBefore;
        if (amountOut < s.minAmountOut) revert StepOutputTooLow(index, amountOut, s.minAmountOut);
    }
}
