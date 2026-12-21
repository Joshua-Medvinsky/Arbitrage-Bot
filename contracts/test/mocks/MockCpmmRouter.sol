// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";

/// @notice Single-hop constant-product router with Uniswap V2 math (0.3% fee). Unit-test helper only.
contract MockCpmmRouter {
    mapping(address => mapping(address => uint256)) public reserve; // reserve[tokenIn][tokenOut] = reserve of tokenIn

    /// @dev Caller must have transferred the tokens to this router beforehand.
    function setReserves(address tokenA, address tokenB, uint256 reserveA, uint256 reserveB) external {
        reserve[tokenA][tokenB] = reserveA;
        reserve[tokenB][tokenA] = reserveB;
    }

    function getAmountOut(uint256 amountIn, address tokenIn, address tokenOut) public view returns (uint256) {
        uint256 rIn = reserve[tokenIn][tokenOut];
        uint256 rOut = reserve[tokenOut][tokenIn];
        uint256 amountInWithFee = amountIn * 997;
        return (amountInWithFee * rOut) / (rIn * 1000 + amountInWithFee);
    }

    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 /* deadline */
    ) external returns (uint256[] memory amounts) {
        require(path.length == 2, "path");
        uint256 out = getAmountOut(amountIn, path[0], path[1]);
        require(out >= amountOutMin, "INSUFFICIENT_OUTPUT_AMOUNT");
        require(IERC20(path[0]).transferFrom(msg.sender, address(this), amountIn), "transferFrom");
        require(IERC20(path[1]).transfer(to, out), "transfer");
        reserve[path[0]][path[1]] += amountIn;
        reserve[path[1]][path[0]] -= out;
        amounts = new uint256[](2);
        amounts[0] = amountIn;
        amounts[1] = out;
    }
}
