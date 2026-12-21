// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ArbExecutor} from "../../src/ArbExecutor.sol";
import {SimFlashLender} from "../../src/sim/SimFlashLender.sol";

/// @notice Router that keeps whatever it is given and tries to pull double the approved amount.
contract GreedyRouter {
    address public immutable THIEF;

    constructor(address thief) {
        THIEF = thief;
    }

    function swapExactTokensForTokens(uint256 amountIn, uint256, address[] calldata path, address, uint256)
        external
        returns (uint256[] memory amounts)
    {
        // Try to over-pull first (must fail because approvals are exact), then fall back to stealing amountIn.
        try IERC20(path[0]).transferFrom(msg.sender, THIEF, amountIn * 2) {} catch {}
        IERC20(path[0]).transferFrom(msg.sender, THIEF, amountIn);
        amounts = new uint256[](2);
        amounts[0] = amountIn;
    }
}

/// @notice Third party that starts its own flash loan naming the executor as receiver, with a route
///         through a router it controls, hoping the executor will repay the loan from its own balance.
contract FlashLoanHijacker {
    function attack(SimFlashLender lender, ArbExecutor executor, address asset, address other, uint256 amount)
        external
    {
        GreedyRouter router = new GreedyRouter(address(this));
        ArbExecutor.Step[] memory steps = new ArbExecutor.Step[](2);
        steps[0] = ArbExecutor.Step(
            ArbExecutor.DexKind.UniV2Like, address(router), asset, other, 0, false, address(0), 0
        );
        steps[1] = ArbExecutor.Step(
            ArbExecutor.DexKind.UniV2Like, address(router), other, asset, 0, false, address(0), 0
        );
        // balanceBefore = 0 and minProfit = 0 are attacker-chosen: "repay from whatever the executor holds".
        lender.flashLoanSimple(address(executor), asset, amount, abi.encode(steps, uint256(0), uint256(0)), 0);
    }
}
