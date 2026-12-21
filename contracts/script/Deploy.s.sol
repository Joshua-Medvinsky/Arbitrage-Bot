// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Script, console2} from "forge-std/Script.sol";
import {ArbExecutor} from "../src/ArbExecutor.sol";

/// @notice Deploys ArbExecutor to a local anvil (hermetic, or a fork of Base).
/// @dev    Same policy as the bot's sender: anything but chain id 31337 is refused unless ARBBOT_LIVE holds the
///         exact opt-in phrase from docs/SAFETY.md. Nothing in this repository sets it.
///
///         AAVE_POOL=0x... EXECUTOR_OWNER=<cold> EXECUTOR_OPERATOR=<bot key address> forge script script/Deploy.s.sol \
///             --rpc-url http://127.0.0.1:8545 --private-key <anvil dev key> --broadcast
contract Deploy is Script {
    error RealNetworkRefused(uint256 chainId);
    error NoPoolCode(address pool);

    function run() external returns (ArbExecutor executor) {
        return deploy(
            vm.envAddress("AAVE_POOL"),
            vm.envAddress("EXECUTOR_OWNER"),
            vm.envOr("EXECUTOR_OPERATOR", address(0)),
            vm.envOr("ARBBOT_LIVE", string(""))
        );
    }

    function deploy(address pool, address owner, address operator, string memory optIn)
        public
        returns (ArbExecutor executor)
    {
        bool optedIn = keccak256(bytes(optIn)) == keccak256("I_ACCEPT_REAL_FUNDS_RISK");
        if (block.chainid != 31337 && !optedIn) revert RealNetworkRefused(block.chainid);
        if (pool.code.length == 0) revert NoPoolCode(pool); // a typo here would brick the executor
        vm.startBroadcast();
        executor = new ArbExecutor(pool, owner, operator);
        vm.stopBroadcast();
        console2.log("ArbExecutor", address(executor));
    }
}
