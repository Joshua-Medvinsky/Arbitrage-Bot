// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test} from "forge-std/Test.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {ArbExecutor} from "../src/ArbExecutor.sol";
import {SimFlashLender} from "../src/sim/SimFlashLender.sol";
import {TestToken} from "../src/sim/TestToken.sol";
import {MockCpmmRouter} from "./mocks/MockCpmmRouter.sol";
import {GreedyRouter, FlashLoanHijacker} from "./mocks/Malicious.sol";

contract ArbExecutorTest is Test {
    TestToken internal weth;
    TestToken internal usdc;
    SimFlashLender internal lender;
    MockCpmmRouter internal cheapDex; // WETH is cheap here (buy WETH)
    MockCpmmRouter internal richDex; // WETH is expensive here (sell WETH)
    ArbExecutor internal executor;

    address internal owner = makeAddr("owner");
    address internal stranger = makeAddr("stranger");

    uint128 internal constant PREMIUM_BPS = 5; // 0.05%, the value read from Aave V3 on Base

    function setUp() public {
        weth = new TestToken("Wrapped Ether", "WETH", 18);
        usdc = new TestToken("USD Coin", "USDC", 6);
        lender = new SimFlashLender(PREMIUM_BPS);
        usdc.mint(address(lender), 10_000_000e6);
        weth.mint(address(lender), 10_000e18);

        cheapDex = new MockCpmmRouter();
        richDex = new MockCpmmRouter();
        // cheapDex: 1 WETH = 2940 USDC ; richDex: 1 WETH = 3000 USDC (~2% gap)
        _seed(cheapDex, 1_000e18, 2_940_000e6);
        _seed(richDex, 1_000e18, 3_000_000e6);

        executor = new ArbExecutor(address(lender), owner, address(0));
    }

    function _seed(MockCpmmRouter dex, uint256 wethAmt, uint256 usdcAmt) internal {
        weth.mint(address(dex), wethAmt);
        usdc.mint(address(dex), usdcAmt);
        dex.setReserves(address(weth), address(usdc), wethAmt, usdcAmt);
    }

    function _route(MockCpmmRouter buy, MockCpmmRouter sell)
        internal
        view
        returns (ArbExecutor.Step[] memory s)
    {
        s = new ArbExecutor.Step[](2);
        s[0] = ArbExecutor.Step(
            ArbExecutor.DexKind.UniV2Like, address(buy), address(usdc), address(weth), 0, false, address(0), 0
        );
        s[1] = ArbExecutor.Step(
            ArbExecutor.DexKind.UniV2Like,
            address(sell),
            address(weth),
            address(usdc),
            0,
            false,
            address(0),
            0
        );
    }

    function _expectedProfit(uint256 amount) internal view returns (int256) {
        uint256 wethOut = cheapDex.getAmountOut(amount, address(usdc), address(weth));
        uint256 usdcBack = richDex.getAmountOut(wethOut, address(weth), address(usdc));
        uint256 premium = _premium(amount);
        return int256(usdcBack) - int256(amount + premium);
    }

    // ------------------------------------------------------------------ happy path

    function test_profitableArb_paysExactProfitToOwner() public {
        uint256 amount = 10_000e6;
        int256 expected = _expectedProfit(amount);
        assertGt(expected, 0, "scenario must be profitable");

        vm.expectEmit(true, true, false, true, address(executor));
        emit ArbExecutor.ArbExecuted(address(usdc), amount, _premium(amount), uint256(expected), owner);
        vm.prank(owner);
        uint256 profit = executor.execute(address(usdc), amount, _route(cheapDex, richDex), 1);

        assertEq(profit, uint256(expected), "returned profit");
        assertEq(usdc.balanceOf(owner), uint256(expected), "owner received profit");
        assertEq(usdc.balanceOf(address(executor)), 0, "executor keeps nothing");
        assertEq(weth.balanceOf(address(executor)), 0, "no intermediate dust");
        assertEq(usdc.allowance(address(executor), address(cheapDex)), 0, "approval reset");
        assertEq(weth.allowance(address(executor), address(richDex)), 0, "approval reset");
    }

    /// Same rounding as the deployed Base pool (ceil), see test/fork/BaseFork.t.sol::test_aavePremiumRoundsUp.
    function _premium(uint256 amount) internal pure returns (uint256) {
        return (amount * PREMIUM_BPS + 9_999) / 10_000;
    }

    function test_premiumRoundingMatchesDeployedAave() public view {
        assertEq(_premium(1), 1); // any non-zero fraction rounds up
        assertEq(_premium(84_542_127), 42_272); // 42271.06 -> 42272 (half-up would give 42271)
        assertEq(_premium(2_000), 1); // exact
        assertEq(lender.FLASHLOAN_PREMIUM_TOTAL(), PREMIUM_BPS);
    }

    // ------------------------------------------------------------------ profit enforcement

    function test_revertsWhenRouteLosesMoney() public {
        // Wrong direction: buy WETH where it is expensive, sell where it is cheap.
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.InsufficientProfit.selector, 0, 0));
        executor.execute(address(usdc), 10_000e6, _route(richDex, cheapDex), 0);
    }

    function test_revertsWhenProfitBelowMinProfit() public {
        uint256 amount = 10_000e6;
        uint256 expected = uint256(_expectedProfit(amount));
        vm.prank(owner);
        vm.expectRevert(
            abi.encodeWithSelector(ArbExecutor.InsufficientProfit.selector, expected, expected + 1)
        );
        executor.execute(address(usdc), amount, _route(cheapDex, richDex), expected + 1);
    }

    function test_exactMinProfitSucceeds() public {
        uint256 amount = 10_000e6;
        uint256 expected = uint256(_expectedProfit(amount));
        vm.prank(owner);
        assertEq(executor.execute(address(usdc), amount, _route(cheapDex, richDex), expected), expected);
    }

    function test_stepMinAmountOutEnforced() public {
        ArbExecutor.Step[] memory s = _route(cheapDex, richDex);
        s[0].minAmountOut = type(uint128).max;
        vm.prank(owner);
        vm.expectRevert(bytes("INSUFFICIENT_OUTPUT_AMOUNT"));
        executor.execute(address(usdc), 10_000e6, s, 0);
    }

    function test_idleBalanceIsNotCountedAsProfit() public {
        usdc.mint(address(executor), 5_000e6); // pre-existing balance
        uint256 amount = 10_000e6;
        uint256 expected = uint256(_expectedProfit(amount));
        vm.prank(owner);
        uint256 profit = executor.execute(address(usdc), amount, _route(cheapDex, richDex), 0);
        assertEq(profit, expected);
        assertEq(usdc.balanceOf(address(executor)), 5_000e6, "idle balance untouched");
    }

    // ------------------------------------------------------------------ access control & validation

    function test_onlyOwnerCanExecute() public {
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, stranger));
        executor.execute(address(usdc), 1e6, _route(cheapDex, richDex), 0);
    }

    function test_onlyOwnerCanRescue() public {
        usdc.mint(address(executor), 1e6);
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, stranger));
        executor.rescue(address(usdc), stranger, 1e6);

        vm.prank(owner);
        executor.rescue(address(usdc), owner, 1e6);
        assertEq(usdc.balanceOf(owner), 1e6);
    }

    function test_rejectsZeroAmount() public {
        vm.prank(owner);
        vm.expectRevert(ArbExecutor.ZeroAmount.selector);
        executor.execute(address(usdc), 0, _route(cheapDex, richDex), 0);
    }

    function test_rejectsMalformedRoutes() public {
        ArbExecutor.Step[] memory s = _route(cheapDex, richDex);
        vm.startPrank(owner);

        vm.expectRevert(ArbExecutor.InvalidRoute.selector); // route must start in the borrowed asset
        executor.execute(address(weth), 1e18, s, 0);

        ArbExecutor.Step[] memory one = new ArbExecutor.Step[](1);
        one[0] = s[0];
        vm.expectRevert(ArbExecutor.InvalidRoute.selector); // a single hop cannot be a cycle
        executor.execute(address(usdc), 1e6, one, 0);

        s[1].tokenIn = address(usdc); // broken chain
        vm.expectRevert(ArbExecutor.InvalidRoute.selector);
        executor.execute(address(usdc), 1e6, s, 0);

        s = _route(cheapDex, richDex);
        s[1].router = address(0);
        vm.expectRevert(ArbExecutor.InvalidRoute.selector);
        executor.execute(address(usdc), 1e6, s, 0);
        vm.stopPrank();
    }

    // ------------------------------------------------------------------ attacks

    function test_attack_foreignFlashLoanNamingExecutorIsRejected() public {
        usdc.mint(address(executor), 50_000e6); // idle funds an attacker would like to drain
        FlashLoanHijacker hijacker = new FlashLoanHijacker();
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.UnauthorizedInitiator.selector, address(hijacker)));
        hijacker.attack(lender, executor, address(usdc), address(weth), 20_000e6);
        assertEq(usdc.balanceOf(address(executor)), 50_000e6, "executor balance unchanged");
        assertEq(usdc.balanceOf(address(hijacker)), 0, "attacker got nothing");
    }

    function test_attack_directCallbackIsRejected() public {
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.UnauthorizedLender.selector, stranger));
        executor.executeOperation(address(usdc), 1e6, 0, address(executor), "");
    }

    /// Without the lender check, anyone could call the callback directly with initiator = executor and a
    /// route through a router they control, paying themselves out of the executor's idle balance.
    function test_attack_directCallbackCannotSpendIdleFunds() public {
        usdc.mint(address(executor), 50_000e6);
        GreedyRouter thief = new GreedyRouter(stranger);
        ArbExecutor.Step[] memory s = _route(cheapDex, richDex);
        s[0].router = address(thief);
        s[1].router = address(thief);
        bytes memory params = abi.encode(s, uint256(0), uint256(0));
        vm.prank(stranger);
        (bool ok,) = address(executor)
            .call(
                abi.encodeCall(
                    executor.executeOperation, (address(usdc), 10_000e6, 0, address(executor), params)
                )
            );
        assertFalse(ok, "direct callback must be rejected");
        assertEq(usdc.balanceOf(address(executor)), 50_000e6, "idle funds untouched");
        assertEq(usdc.balanceOf(stranger), 0, "caller got nothing");
    }

    function test_attack_greedyRouterCannotOverPullOrKeepFunds() public {
        usdc.mint(address(executor), 50_000e6);
        GreedyRouter greedy = new GreedyRouter(stranger);
        ArbExecutor.Step[] memory s = _route(cheapDex, richDex);
        s[0].router = address(greedy);
        vm.prank(owner);
        vm.expectRevert(); // swallows the loan -> cannot repay with profit -> whole tx reverts
        executor.execute(address(usdc), 20_000e6, s, 0);
        assertEq(usdc.balanceOf(address(executor)), 50_000e6, "idle funds untouched");
        assertEq(usdc.balanceOf(stranger), 0, "thief got nothing");
    }

    // ------------------------------------------------------------------ fuzz

    /// Property: for any pool depths, gap and size, execute() either reverts or pays the owner >= minProfit,
    /// and the executor never ends with less than it started with.
    function testFuzz_neverLosesFunds(
        uint256 cheapUsdc,
        uint256 richUsdc,
        uint256 amount,
        uint256 minProfit,
        uint256 idle
    ) public {
        cheapDex = new MockCpmmRouter();
        richDex = new MockCpmmRouter();
        _seed(cheapDex, 100e18, bound(cheapUsdc, 100_000e6, 600_000e6));
        _seed(richDex, 100e18, bound(richUsdc, 100_000e6, 600_000e6));
        amount = bound(amount, 1e6, 1_000_000e6);
        minProfit = bound(minProfit, 0, 10_000e6);
        idle = bound(idle, 0, 1_000_000e6);
        usdc.mint(address(executor), idle);

        int256 expected = _expectedProfit(amount);
        uint256 ownerBefore = usdc.balanceOf(owner);
        vm.prank(owner);
        try executor.execute(address(usdc), amount, _route(cheapDex, richDex), minProfit) returns (
            uint256 profit
        ) {
            assertGe(profit, minProfit, "profit below floor");
            assertEq(usdc.balanceOf(owner) - ownerBefore, profit, "owner paid exactly the profit");
            assertEq(int256(profit), expected, "matches off-chain constant-product math");
        } catch {
            assertLt(expected, int256(minProfit), "reverted although the trade met minProfit");
            assertEq(usdc.balanceOf(owner), ownerBefore, "no payout on revert");
        }
        assertEq(usdc.balanceOf(address(executor)), idle, "executor balance preserved");
        assertEq(weth.balanceOf(address(executor)), 0, "no stranded intermediate");
    }
}
