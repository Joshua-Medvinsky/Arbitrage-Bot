// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {IFlashLoanSimpleReceiver} from "../interfaces/IAaveV3Pool.sol";

/// @notice Local stand-in for the Aave V3 Pool's `flashLoanSimple`, used ONLY by the simulation environment.
/// @dev Mirrors Aave V3 semantics that matter to a receiver:
///      - premium = ceil(amount * FLASHLOAN_PREMIUM_TOTAL / 1e4): the deployed Base pool (POOL_REVISION 12)
///        rounds the premium UP (proven in test/fork/BaseFork.t.sol::test_aavePremiumRoundsUp), unlike the
///        half-up percentMul of early Aave V3 releases
///      - funds are transferred to the receiver before the callback
///      - `initiator` passed to the callback is msg.sender of flashLoanSimple
///      - after the callback returns true, amount + premium is pulled with transferFrom
///      The real Aave pool is exercised in the Base fork tests.
contract SimFlashLender {
    using SafeERC20 for IERC20;

    uint256 internal constant PERCENTAGE_FACTOR = 1e4;

    // Name must match the Aave V3 Pool getter so the bot reads it the same way on both chains.
    // forge-lint: disable-next-line(mixed-case-variable)
    uint128 public FLASHLOAN_PREMIUM_TOTAL;
    address public immutable ADMIN;

    error InvalidFlashloanExecutorReturn();
    error NotAdmin();

    constructor(uint128 premiumBps) {
        FLASHLOAN_PREMIUM_TOTAL = premiumBps;
        ADMIN = msg.sender;
    }

    function setPremium(uint128 premiumBps) external {
        if (msg.sender != ADMIN) revert NotAdmin();
        FLASHLOAN_PREMIUM_TOTAL = premiumBps;
    }

    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 /* referralCode */
    ) external {
        uint256 premium = (amount * FLASHLOAN_PREMIUM_TOTAL + PERCENTAGE_FACTOR - 1) / PERCENTAGE_FACTOR;
        IERC20(asset).safeTransfer(receiverAddress, amount);
        if (!IFlashLoanSimpleReceiver(receiverAddress)
                .executeOperation(asset, amount, premium, msg.sender, params)) {
            revert InvalidFlashloanExecutorReturn();
        }
        IERC20(asset).safeTransferFrom(receiverAddress, address(this), amount + premium);
    }
}
