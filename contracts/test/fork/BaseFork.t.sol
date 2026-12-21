// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test, console2} from "forge-std/Test.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ArbExecutor} from "../../src/ArbExecutor.sol";
import {IAaveV3Pool, IFlashLoanSimpleReceiver} from "../../src/interfaces/IAaveV3Pool.sol";
import {IV3SwapRouter, IAerodromeRouter} from "../../src/interfaces/IDexRouters.sol";

interface IWETH {
    function deposit() external payable;
}

/// @notice The legacy SwapRouter (V1) struct the old contract used: it has a `deadline` field that
///         SwapRouter02 does not, so the ABI-encoded call has the wrong selector and layout.
interface ILegacySwapRouter {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256);
}

/// @notice Records the premium Aave actually charges, then repays.
contract PremiumProbe is IFlashLoanSimpleReceiver {
    uint256 public lastPremium;

    function borrow(IAaveV3Pool pool, address asset, uint256 amount) external {
        pool.flashLoanSimple(address(this), asset, amount, "", 0);
    }

    function executeOperation(address asset, uint256 amount, uint256 premium, address, bytes calldata)
        external
        returns (bool)
    {
        lastPremium = premium;
        IERC20(asset).approve(msg.sender, amount + premium);
        return true;
    }
}

/// @notice Runs against real Base contracts at a pinned block. `forge test --profile fork` with BASE_RPC_URL set.
contract BaseForkTest is Test {
    IAaveV3Pool internal constant AAVE = IAaveV3Pool(0xA238Dd80C259a72e81d7e4664a9801593F98d1c5);
    address internal constant WETH = 0x4200000000000000000000000000000000000006;
    address internal constant USDC = 0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913;
    address internal constant SWAP_ROUTER_02 = 0x2626664c2603336E57B271c5C0b26F421741e481;
    address internal constant AERO_ROUTER = 0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43;
    address internal constant AERO_FACTORY = 0x420DD381b31aEf6683db6B902084cB0FFECe40Da;

    ArbExecutor internal executor;
    address internal owner = makeAddr("owner");
    address internal trader = makeAddr("trader");

    function setUp() public {
        vm.createSelectFork(vm.envString("BASE_RPC_URL"), vm.envOr("ARBBOT_FORK_BLOCK", uint256(73_190_000)));
        executor = new ArbExecutor(address(AAVE), owner, address(0));
        vm.deal(trader, 100 ether);
        vm.prank(trader);
        IWETH(WETH).deposit{value: 50 ether}();
    }

    /// The old contract called SwapRouter02 with the legacy 8-field struct: that call reverts.
    function test_legacySwapRouterStructRevertsOnSwapRouter02() public {
        vm.startPrank(trader);
        IERC20(WETH).approve(SWAP_ROUTER_02, 1 ether);
        vm.expectRevert();
        ILegacySwapRouter(SWAP_ROUTER_02)
            .exactInputSingle(
                ILegacySwapRouter.ExactInputSingleParams(
                    WETH, USDC, 500, trader, block.timestamp, 1 ether, 0, 0
                )
            );
        uint256 out = IV3SwapRouter(SWAP_ROUTER_02)
            .exactInputSingle(IV3SwapRouter.ExactInputSingleParams(WETH, USDC, 500, trader, 1 ether, 0, 0));
        vm.stopPrank();
        assertGt(out, 0);
    }

    /// The bot predicts Aave's premium off-chain. This pins the exact rounding of the deployed pool.
    function test_aavePremiumRoundsUp() public {
        assertEq(AAVE.FLASHLOAN_PREMIUM_TOTAL(), 5);
        PremiumProbe probe = new PremiumProbe();
        deal(USDC, address(probe), 1_000e6);
        // amount*5/1e4 has fractional parts .0635, .5, .9995 and 0: covers round-down/half/up/exact
        uint256[4] memory amounts = [uint256(84_542_127), 1_000_100, 1_999_999, 10_000e6];
        for (uint256 i; i < amounts.length; i++) {
            probe.borrow(AAVE, USDC, amounts[i]);
            uint256 ceil = (amounts[i] * 5 + 9_999) / 10_000;
            console2.log("amount", amounts[i], "premium", probe.lastPremium());
            assertEq(probe.lastPremium(), ceil, "premium is not ceil(amount * bps / 1e4)");
        }
    }

    /// A third party starts its own Aave flash loan naming the executor as receiver: rejected.
    function test_realAave_foreignFlashLoanIsRejected() public {
        ArbExecutor.Step[] memory steps = _route(1, 0);
        bytes memory params = abi.encode(steps, uint256(0), uint256(0));
        vm.prank(trader);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.UnauthorizedInitiator.selector, trader));
        AAVE.flashLoanSimple(address(executor), USDC, 1_000e6, params, 0);
    }

    /// Induce a gap on Aerodrome, then close it with a real Aave flash loan across Aerodrome and Uniswap V3.
    function test_realAave_inducedArbitrageIsProfitable() public {
        // Whale dumps 3 WETH on Aerodrome's volatile WETH/USDC pool: WETH becomes cheap there.
        vm.startPrank(trader);
        IERC20(WETH).approve(AERO_ROUTER, 3 ether);
        IAerodromeRouter.Route[] memory r = new IAerodromeRouter.Route[](1);
        r[0] = IAerodromeRouter.Route(WETH, USDC, false, AERO_FACTORY);
        IAerodromeRouter(AERO_ROUTER).swapExactTokensForTokens(3 ether, 0, r, trader, block.timestamp);
        vm.stopPrank();

        // Borrow USDC, buy WETH on Aerodrome, sell it on Uniswap V3 0.05%.
        uint256 amount = 2_000e6;
        uint256 before = IERC20(USDC).balanceOf(owner);
        vm.prank(owner);
        uint256 profit = executor.execute(USDC, amount, _route(1, 1), 1);
        assertGt(profit, 0);
        assertEq(IERC20(USDC).balanceOf(owner) - before, profit, "owner did not receive exactly the profit");
        assertEq(IERC20(USDC).balanceOf(address(executor)), 0, "executor kept funds");
        assertEq(IERC20(WETH).balanceOf(address(executor)), 0, "executor kept intermediate token");
        assertEq(IERC20(USDC).allowance(address(executor), AERO_ROUTER), 0, "lingering approval");
    }

    /// Without the gap, the same route is unprofitable and the whole transaction reverts.
    function test_realAave_noGapReverts() public {
        vm.prank(owner);
        vm.expectRevert();
        executor.execute(USDC, 2_000e6, _route(1, 1), 1);
    }

    function _route(uint256 minA, uint256 minB) internal pure returns (ArbExecutor.Step[] memory s) {
        s = new ArbExecutor.Step[](2);
        s[0] = ArbExecutor.Step(
            ArbExecutor.DexKind.AerodromeV2, AERO_ROUTER, USDC, WETH, 0, false, AERO_FACTORY, minA
        );
        s[1] = ArbExecutor.Step(
            ArbExecutor.DexKind.UniV3, SWAP_ROUTER_02, WETH, USDC, 500, false, address(0), minB
        );
    }
}
