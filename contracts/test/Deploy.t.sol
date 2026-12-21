// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test} from "forge-std/Test.sol";
import {Deploy} from "../script/Deploy.s.sol";
import {ArbExecutor} from "../src/ArbExecutor.sol";
import {SimFlashLender} from "../src/sim/SimFlashLender.sol";

/// The deploy script follows the same rule as the bot's sender: local anvil only, unless explicitly opted in.
contract DeployTest is Test {
    Deploy internal script = new Deploy();
    address internal pool = address(new SimFlashLender(5));
    address internal owner = makeAddr("owner");
    address internal operator = makeAddr("operator");

    function test_deploysOnLocalAnvilWithTheRightPoolOwnerAndOperator() public {
        ArbExecutor e = script.deploy(pool, owner, operator, "");
        assertEq(address(e.AAVE_POOL()), pool);
        assertEq(e.owner(), owner);
        assertEq(e.operator(), operator);
    }

    function test_refusesRealNetworks() public {
        uint256[4] memory ids = [uint256(8453), 84532, 1, 42161];
        for (uint256 i = 0; i < ids.length; ++i) {
            vm.chainId(ids[i]);
            vm.expectRevert(abi.encodeWithSelector(Deploy.RealNetworkRefused.selector, ids[i]));
            script.deploy(pool, owner, operator, "");
            vm.expectRevert(abi.encodeWithSelector(Deploy.RealNetworkRefused.selector, ids[i]));
            script.deploy(pool, owner, operator, "yes");
        }
    }

    function test_refusesAPoolAddressWithoutCode() public {
        vm.expectRevert(abi.encodeWithSelector(Deploy.NoPoolCode.selector, address(0xdead)));
        script.deploy(address(0xdead), owner, operator, "");
    }
}
