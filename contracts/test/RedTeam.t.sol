// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

import {Test, Vm} from "forge-std/Test.sol";
import {IERC20Errors} from "@openzeppelin/contracts/interfaces/draft-IERC6093.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuardTransient} from "@openzeppelin/contracts/utils/ReentrancyGuardTransient.sol";
import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";
import {ArbExecutor} from "../src/ArbExecutor.sol";
import {SimFlashLender} from "../src/sim/SimFlashLender.sol";
import {TestToken} from "../src/sim/TestToken.sol";
import {
    AcceptsAnyCall,
    FalseToken,
    FeeToken,
    HookToken,
    NestingOwner,
    NoReturnToken,
    OverchargingLender,
    ProbeRouter,
    RawRouter,
    ReceiveHookToken,
    RejectsEth,
    SilentLender
} from "./mocks/RedTeamMocks.sol";

/// @notice Adversarial review of ArbExecutor.
///         test_fixed_*  problems the review found, now regression tests of the fixed behaviour.
///         test_probe_*  attack ideas the contract withstands: keep them as regression tests.
contract RedTeamTest is Test {
    TestToken internal usdc;
    TestToken internal weth;
    SimFlashLender internal lender;
    ProbeRouter internal buy;
    ProbeRouter internal sell;
    ArbExecutor internal executor;

    address internal owner = makeAddr("owner");
    address internal stranger = makeAddr("stranger");
    address internal thief = makeAddr("thief");

    // 2000 USDC buys 1 WETH, which sells for 2100 USDC. The 5 bps premium is 1 USDC, so the profit is 99 USDC.
    uint256 internal constant AMOUNT = 2_000e6;
    uint256 internal constant PREMIUM = 1e6;
    uint256 internal constant PROFIT = 99e6;

    function setUp() public {
        usdc = new TestToken("USD Coin", "USDC", 6);
        weth = new TestToken("Wrapped Ether", "WETH", 18);
        lender = new SimFlashLender(5);
        buy = new ProbeRouter();
        sell = new ProbeRouter();
        executor = new ArbExecutor(address(lender), owner, address(0));
        usdc.mint(address(lender), 1e15);
        _fund(usdc, weth);
    }

    /// Prices and inventory for asset -> mid on `buy` and mid -> asset on `sell`.
    function _fund(TestToken asset, TestToken mid) internal {
        asset.mint(address(sell), 1e15);
        mid.mint(address(buy), 1e27);
        buy.setPrice(address(asset), address(mid), 1e12, 2_000);
        sell.setPrice(address(mid), address(asset), 2_100, 1e12);
    }

    function _step(
        ArbExecutor.DexKind kind,
        address router,
        address tokenIn,
        address tokenOut,
        uint256 minOut
    ) internal pure returns (ArbExecutor.Step memory) {
        return ArbExecutor.Step(kind, router, tokenIn, tokenOut, 0, false, address(0), minOut);
    }

    function _route(address asset, address mid) internal view returns (ArbExecutor.Step[] memory s) {
        s = new ArbExecutor.Step[](2);
        s[0] = _step(ArbExecutor.DexKind.UniV2Like, address(buy), asset, mid, 0);
        s[1] = _step(ArbExecutor.DexKind.UniV2Like, address(sell), mid, asset, 0);
    }

    function _execute(address asset, address mid, uint256 minProfit) internal returns (uint256) {
        ArbExecutor.Step[] memory s = _route(asset, mid);
        vm.prank(owner);
        return executor.execute(asset, AMOUNT, s, minProfit);
    }

    // ============================================================================ found in review, fixed

    /// The bot's key only trades. Profit goes to the cold owner, and a stolen hot key can take nothing.
    function test_fixed_hotOperatorTradesForAColdOwner() public {
        address cold = makeAddr("cold");
        address hot = makeAddr("hot");
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        vm.expectEmit();
        emit ArbExecutor.OperatorChanged(address(0), hot);
        ArbExecutor ex = new ArbExecutor(address(lender), cold, hot);
        weth.mint(address(ex), 5e18);
        vm.deal(address(ex), 1 ether);

        bytes memory denied = abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, hot);
        vm.startPrank(hot);
        ex.execute(address(usdc), AMOUNT, s, 1);
        vm.expectRevert(denied);
        ex.rescue(address(weth), hot, 5e18);
        vm.expectRevert(denied);
        ex.rescueEth(payable(hot), 1 ether);
        vm.expectRevert(denied);
        ex.setOperator(thief);
        vm.expectRevert(denied);
        ex.transferOwnership(hot);
        vm.stopPrank();
        assertEq(usdc.balanceOf(cold), PROFIT, "profit goes to the owner");
        assertEq(usdc.balanceOf(hot), 0);

        vm.prank(cold);
        ex.setOperator(address(0)); // the hot key leaks: one call from the owner shuts it out
        vm.prank(hot);
        vm.expectRevert(denied);
        ex.execute(address(usdc), AMOUNT, s, 1);
        vm.prank(cold);
        ex.execute(address(usdc), AMOUNT, s, 1); // the owner can always trade
    }

    function test_fixed_ownershipCannotBeRenounced() public {
        vm.prank(owner);
        vm.expectRevert(ArbExecutor.RenounceDisabled.selector);
        executor.renounceOwnership();
        assertEq(executor.owner(), owner);
    }

    /// Uniswap V3 fills only part of a swap when liquidity runs out. The unsold rest used to stay behind while the
    /// trade reported success.
    function test_fixed_partialFillOfAMiddleStepReverts() public {
        sell.setPrice(address(weth), address(usdc), 4_200, 1e12);
        sell.misbehave(thief, 0, 5_000, 10_000); // uses half of the WETH: 0.5 WETH -> 2100 USDC
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        s[1].kind = ArbExecutor.DexKind.UniV3;
        s[1].minAmountOut = 2_100e6; // the output floor alone would not notice
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.InputNotFullySpent.selector, 1, 0.5e18, 1e18));
        executor.execute(address(usdc), AMOUNT, s, 1);
    }

    function test_fixed_rescueToZeroAddressReverts() public {
        vm.deal(address(executor), 1 ether);
        usdc.mint(address(executor), 1);
        vm.startPrank(owner);
        vm.expectRevert(ArbExecutor.ZeroAddress.selector);
        executor.rescueEth(payable(address(0)), 1 ether);
        vm.expectRevert(ArbExecutor.ZeroAddress.selector);
        executor.rescue(address(usdc), address(0), 1);
    }

    /// Not even a contract that accepts any call (WETH9 does) passes for a lending pool.
    function test_fixed_constructorRejectsAnythingThatIsNotAPool() public {
        address notAPool = address(new AcceptsAnyCall());
        vm.expectRevert();
        new ArbExecutor(notAPool, owner, address(0));
        vm.expectRevert();
        new ArbExecutor(address(0), owner, address(0));
    }

    function test_fixed_hugeMinProfitIsInsufficientProfitNotAPanic() public {
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        vm.prank(owner);
        vm.expectRevert(
            abi.encodeWithSelector(ArbExecutor.InsufficientProfit.selector, PROFIT, type(uint256).max)
        );
        executor.execute(address(usdc), AMOUNT, s, type(uint256).max);
    }

    /// An owner contract that starts another trade while it is being paid used to corrupt the premium in the event.
    function test_fixed_tradesCannotNest() public {
        ReceiveHookToken asset = new ReceiveHookToken();
        asset.mint(address(lender), 1e15);
        _fund(asset, weth);
        NestingOwner wallet = new NestingOwner();
        asset.setHooked(address(wallet));
        executor = new ArbExecutor(address(lender), address(wallet), address(0));
        vm.expectRevert(ReentrancyGuardTransient.ReentrancyGuardReentrantCall.selector);
        wallet.run(executor, address(asset), AMOUNT, AMOUNT / 2, _route(address(asset), address(weth)));
    }

    /// A token that takes its fee from the sender on top of the amount used to eat the idle balance.
    function test_fixed_senderPaysFeeTokenCannotEatIdleBalance() public {
        FeeToken fee = new FeeToken(100, true);
        _fund(usdc, fee);
        fee.mint(address(executor), 10e18);
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.InputNotFullySpent.selector, 1, 1.01e18, 1e18));
        executor.execute(address(usdc), AMOUNT, _route(address(usdc), address(fee)), 1);
    }

    // ============================================================================ probes: reentrancy

    /// Every state-changing entry point, plus a nested flash loan naming the executor as the receiver.
    function _attacks(address attacker, ArbExecutor.Step[] memory s) internal {
        ProbeRouter a = ProbeRouter(attacker); // HookToken shares addAttack()
        address ex = address(executor);
        bytes memory params = abi.encode(s, uint256(0), uint256(0));
        a.addAttack(ex, abi.encodeCall(executor.execute, (address(usdc), 1e6, s, 0)));
        a.addAttack(ex, abi.encodeCall(executor.executeOperation, (address(usdc), 1e6, 0, ex, params)));
        a.addAttack(ex, abi.encodeCall(executor.rescue, (address(usdc), attacker, 1)));
        a.addAttack(ex, abi.encodeCall(executor.rescueEth, (payable(attacker), 0)));
        a.addAttack(ex, abi.encodeCall(executor.transferOwnership, (attacker)));
        a.addAttack(ex, abi.encodeCall(executor.acceptOwnership, ()));
        a.addAttack(ex, abi.encodeCall(executor.renounceOwnership, ()));
        a.addAttack(
            address(lender), abi.encodeCall(lender.flashLoanSimple, (ex, address(usdc), 1e6, params, 0))
        );
    }

    function test_probe_routerCannotReenterMidSwap() public {
        usdc.mint(address(executor), 50_000e6);
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        _attacks(address(buy), s);
        _attacks(address(sell), s);
        assertEq(_execute(address(usdc), address(weth), PROFIT), PROFIT, "trade unaffected");
        assertEq(buy.attempts() + sell.attempts(), 16, "every attack was tried");
        assertEq(buy.successes() + sell.successes(), 0, "no attack got through");
        assertEq(usdc.balanceOf(address(executor)), 50_000e6);
        assertEq(executor.owner(), owner);
    }

    function test_probe_tokenHookCannotReenterMidSwap() public {
        HookToken hook = new HookToken();
        _fund(usdc, hook);
        usdc.mint(address(executor), 50_000e6);
        _attacks(address(hook), _route(address(usdc), address(hook)));
        hook.arm(true);
        assertEq(_execute(address(usdc), address(hook), PROFIT), PROFIT, "trade unaffected");
        assertEq(hook.attempts(), 16, "attacked on both transfers of the token");
        assertEq(hook.successes(), 0, "no attack got through");
        assertEq(usdc.balanceOf(address(executor)), 50_000e6);
        assertEq(executor.owner(), owner);
    }

    // ============================================================================= probes: approvals

    /// The trade SUCCEEDS here, so a theft would stay on chain. (In the existing greedy-router test the whole
    /// transaction reverts, which would also hide a successful over-pull.)
    function test_probe_routerCannotOverPullIdleTokensOnSuccessfulTrade() public {
        weth.mint(address(executor), 100e18);
        sell.misbehave(thief, 1e18, 10_000, 10_000);
        assertEq(_execute(address(usdc), address(weth), PROFIT), PROFIT);
        assertEq(sell.stolen(), 0);
        assertEq(weth.balanceOf(thief), 0, "over-pull failed");
        assertEq(weth.balanceOf(address(executor)), 100e18, "idle WETH untouched");
        assertEq(buy.seen(0).allowance, AMOUNT, "approval is exactly the amount in");
        assertEq(sell.seen(0).allowance, 1e18, "approval is exactly the amount in");
    }

    /// A router that uses less than its approval must not be able to come back for the rest.
    function test_probe_unusedApprovalIsRevokedAfterEachStep() public {
        usdc.mint(address(executor), 5_000e6); // something to steal after the trade
        buy.misbehave(thief, 0, 5_000, 10_000); // uses 1000 of the 2000 USDC: the rest goes back to the loan
        assertEq(_execute(address(usdc), address(weth), 1), 1_000e6 + 1_050e6 - AMOUNT - PREMIUM);
        assertEq(buy.seen(0).allowance, AMOUNT, "half of this approval was not used");
        assertEq(buy.pullLater(address(usdc), address(executor)), 0, "no approval left");
        assertEq(usdc.balanceOf(thief), 0);
        assertEq(usdc.balanceOf(address(executor)), 5_000e6);
        assertEq(usdc.allowance(address(executor), address(lender)), 0, "none for the pool either");
    }

    function test_probe_lenderCannotPullMoreThanQuotedPremium() public {
        OverchargingLender greedy = new OverchargingLender(50e6);
        usdc.mint(address(greedy), AMOUNT);
        executor = new ArbExecutor(address(greedy), owner, address(0));
        usdc.mint(address(executor), 1_000e6);
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        vm.prank(owner);
        vm.expectRevert(
            abi.encodeWithSelector(
                IERC20Errors.ERC20InsufficientAllowance.selector, address(greedy), AMOUNT, AMOUNT + 50e6
            )
        );
        executor.execute(address(usdc), AMOUNT, s, 0);
    }

    // ============================================================================ probes: accounting

    /// The executor's own check, not the router's: this router ignores the floor and lies in its return value.
    function test_probe_lyingRouterHitsStepOutputTooLow() public {
        sell.misbehave(thief, 0, 10_000, 9_900);
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        s[1].minAmountOut = 2_100e6;
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.StepOutputTooLow.selector, 1, 2_079e6, 2_100e6));
        executor.execute(address(usdc), AMOUNT, s, 0);
    }

    function test_probe_idleIntermediateBalanceIsNeitherSoldNorCountedAsProfit() public {
        weth.mint(address(executor), 5e18);
        assertEq(_execute(address(usdc), address(weth), PROFIT), PROFIT, "only the trade's own profit");
        assertEq(sell.seen(0).amountIn, 1e18, "only the WETH bought in step 0 was sold");
        assertEq(weth.balanceOf(address(executor)), 5e18);
    }

    /// asset -> WETH -> asset -> WETH -> asset: the asset is also an intermediate token.
    function test_probe_routeThatRevisitsTheAssetAccountsCorrectly() public {
        usdc.mint(address(executor), 7e6);
        ArbExecutor.Step[] memory one = _route(address(usdc), address(weth));
        ArbExecutor.Step[] memory s = new ArbExecutor.Step[](4);
        (s[0], s[1], s[2], s[3]) = (one[0], one[1], one[0], one[1]);
        vm.prank(owner);
        uint256 profit = executor.execute(address(usdc), AMOUNT, s, 0);
        assertEq(profit, 2_205e6 - AMOUNT - PREMIUM, "2000 * 1.05^2 - loan - premium");
        assertEq(usdc.balanceOf(address(executor)), 7e6, "idle asset untouched");
    }

    /// If the pool never calls back, minProfit still protects the owner from a false success.
    function test_probe_minProfitIsRecheckedAfterTheLoan() public {
        executor = new ArbExecutor(address(new SilentLender()), owner, address(0));
        usdc.mint(address(executor), 1_000e6);
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(ArbExecutor.InsufficientProfit.selector, 0, 1));
        executor.execute(address(usdc), AMOUNT, s, 1);
    }

    /// A complete fill half of the time, otherwise a random partial one.
    function _fillBps(uint256 seed) private pure returns (uint256) {
        return seed % 2 == 0 ? 10_000 : bound(seed, 0, 10_000);
    }

    /// Whatever two hostile routers do, a trade that goes through never costs the executor its idle asset or
    /// its idle intermediate token, never pays the owner less than minProfit, and leaves no approval.
    function testFuzz_probe_hostileRoutersCannotTouchIdleBalances(
        uint256[2] memory over,
        uint256[2] memory pull,
        uint256[2] memory pay,
        uint256 kinds,
        uint256 idleAsset,
        uint256 idleMid,
        uint256 minProfit
    ) public {
        idleAsset = bound(idleAsset, 0, 10_000e6);
        idleMid = bound(idleMid, 0, 100e18);
        minProfit = bound(minProfit, 0, 200e6);
        usdc.mint(address(executor), idleAsset);
        weth.mint(address(executor), idleMid);
        buy.misbehave(thief, bound(over[0], 0, 5_000e6), _fillBps(pull[0]), bound(pay[0], 5_000, 20_000));
        sell.misbehave(thief, bound(over[1], 0, 50e18), _fillBps(pull[1]), bound(pay[1], 5_000, 20_000));
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        s[0].kind = ArbExecutor.DexKind(kinds % 3);
        s[1].kind = ArbExecutor.DexKind((kinds / 3) % 3);

        vm.prank(owner);
        try executor.execute(address(usdc), AMOUNT, s, minProfit) returns (uint256 profit) {
            assertGe(profit, minProfit);
            assertEq(usdc.balanceOf(owner), profit);
        } catch {
            assertEq(usdc.balanceOf(owner), 0);
        }
        assertEq(usdc.balanceOf(address(executor)), idleAsset, "idle asset");
        assertGe(weth.balanceOf(address(executor)), idleMid, "idle intermediate");
        // A router may keep what it was approved for in this trade (minAmountOut limits that), never more.
        assertLe(usdc.balanceOf(thief), AMOUNT, "at most the amount in");
        assertLe(weth.balanceOf(thief), 2e18, "at most the amount in (step 0 pays 2 WETH at best)");
        assertEq(usdc.allowance(address(executor), address(buy)), 0);
        assertEq(weth.allowance(address(executor), address(sell)), 0);
        assertEq(usdc.allowance(address(executor), address(lender)), 0);
    }

    // ========================================================================= probes: unusual tokens

    function test_probe_feeOnTransferIntermediateSellsOnlyWhatArrived() public {
        FeeToken fee = new FeeToken(100, false);
        _fund(usdc, fee);
        fee.mint(address(executor), 5e18);
        assertEq(_execute(address(usdc), address(fee), 0), 2_079e6 - AMOUNT - PREMIUM);
        assertEq(sell.seen(0).amountIn, 0.99e18, "the received amount, not the router's claim");
        assertEq(fee.balanceOf(address(executor)), 5e18, "idle balance untouched");
    }

    /// The loan arrives short, so step 0 temporarily uses idle funds. The final check still makes them whole.
    function test_probe_feeOnTransferAssetNeverCostsIdleFunds() public {
        FeeToken fee = new FeeToken(100, false);
        fee.mint(address(lender), 1e27);
        fee.mint(address(sell), 1e27);
        buy.setPrice(address(fee), address(weth), 1, 1);
        sell.setPrice(address(weth), address(fee), 105, 100);
        ArbExecutor.Step[] memory s = _route(address(fee), address(weth));

        vm.startPrank(owner);
        vm.expectRevert(); // without idle funds the first swap cannot be paid
        executor.execute(address(fee), 100e18, s, 0);

        fee.mint(address(executor), 10e18);
        uint256 profit = executor.execute(address(fee), 100e18, s, 0);
        vm.stopPrank();
        // 99 arrive, 100 are sold, 103.95 come back, 100.05 are repaid
        assertEq(profit, 2.9e18, "profit is net of the short loan");
        assertEq(fee.balanceOf(address(executor)), 10e18, "idle balance restored");
    }

    function test_probe_tokensWithoutReturnValuesWork() public {
        NoReturnToken usdt = new NoReturnToken();
        address up = address(new RawRouter(1, 1));
        address down = address(new RawRouter(105, 100));
        usdt.mint(address(lender), 1_000_000e6);
        usdt.mint(down, 1_000_000e6);
        weth.mint(up, 1_000_000e6);
        ArbExecutor.Step[] memory s = _route(address(usdt), address(weth));
        (s[0].router, s[1].router) = (up, down);
        vm.startPrank(owner);
        assertEq(executor.execute(address(usdt), AMOUNT, s, 1), PROFIT);
        assertEq(executor.execute(address(usdt), AMOUNT, s, 1), PROFIT, "repeatable: approvals were reset");
        vm.stopPrank();
        assertEq(usdt.balanceOf(owner), 2 * PROFIT);
        assertEq(usdt.allowance(address(executor), up), 0);
    }

    function test_probe_rescueRejectsTokenThatReturnsFalse() public {
        FalseToken bad = new FalseToken();
        bad.mint(address(executor), 1e18);
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(SafeERC20.SafeERC20FailedOperation.selector, address(bad)));
        executor.rescue(address(bad), owner, 1e18);
    }

    // =================================================================== probes: routes and calldata

    function test_probe_v3AndAerodromeParametersArePassedThrough() public {
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        s[0].kind = ArbExecutor.DexKind.AerodromeV2;
        (s[0].stable, s[0].factory, s[0].minAmountOut) = (true, address(0xFAC), 1e18);
        s[1].kind = ArbExecutor.DexKind.UniV3;
        (s[1].fee, s[1].minAmountOut) = (3_000, 2_100e6);
        vm.prank(owner);
        assertEq(executor.execute(address(usdc), AMOUNT, s, PROFIT), PROFIT);

        ProbeRouter.Seen memory a = buy.seen(0);
        assertEq(uint8(a.kind), uint8(ArbExecutor.DexKind.AerodromeV2));
        assertEq(a.stable, true);
        assertEq(a.factory, address(0xFAC));
        assertEq(a.recipient, address(executor));
        assertEq(a.amountIn, AMOUNT);
        assertEq(a.minOut, 1e18);
        assertEq(a.deadline, block.timestamp);

        ProbeRouter.Seen memory v3 = sell.seen(0);
        assertEq(uint8(v3.kind), uint8(ArbExecutor.DexKind.UniV3));
        assertEq(v3.fee, 3_000);
        assertEq(v3.recipient, address(executor));
        assertEq(v3.amountIn, 1e18);
        assertEq(v3.minOut, 2_100e6);
    }

    function test_probe_inconsistentRoutesAreRejected() public {
        vm.startPrank(owner);
        vm.expectRevert(ArbExecutor.InvalidRoute.selector); // no steps
        executor.execute(address(usdc), AMOUNT, new ArbExecutor.Step[](0), 0);

        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        s[1].tokenOut = address(new TestToken("Other", "OTH", 18)); // does not end in the asset
        vm.expectRevert(ArbExecutor.InvalidRoute.selector);
        executor.execute(address(usdc), AMOUNT, s, 0);

        s[0].tokenOut = address(usdc); // chain is consistent, but step 0 swaps a token into itself
        (s[1].tokenIn, s[1].tokenOut) = (address(usdc), address(usdc));
        vm.expectRevert(ArbExecutor.InvalidRoute.selector);
        executor.execute(address(usdc), AMOUNT, s, 0);
        vm.stopPrank();
    }

    /// The final `else` in _swap is Aerodrome: an unknown kind must not end up there.
    function test_probe_unknownDexKindIsRejected() public {
        bytes memory good = abi.encodeCall(
            executor.execute, (address(usdc), AMOUNT, _route(address(usdc), address(weth)), 0)
        );
        // Step is a static struct, so step 0 (first word: `kind`) follows the selector, four head words and
        // the array length.
        bytes memory bad = bytes.concat(good);
        bad[4 + 5 * 32 + 31] = 0x03;
        vm.startPrank(owner);
        (bool okBad,) = address(executor).call(bad);
        (bool okGood,) = address(executor).call(good);
        vm.stopPrank();
        assertFalse(okBad, "kind 3 rejected");
        assertTrue(okGood, "control: same calldata with a valid kind works");
    }

    // ================================================================= probes: ownership and rescue

    function test_probe_ownershipHandoverIsTwoStep() public {
        ArbExecutor.Step[] memory s = _route(address(usdc), address(weth));
        address next = makeAddr("next");
        vm.prank(owner);
        executor.transferOwnership(next);
        assertEq(executor.owner(), owner, "nothing changes until accepted");

        vm.prank(next);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, next));
        executor.execute(address(usdc), AMOUNT, s, 0);
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, stranger));
        executor.acceptOwnership();

        vm.prank(next);
        executor.acceptOwnership();
        vm.prank(owner);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, owner));
        executor.rescue(address(usdc), owner, 0);
        vm.prank(next);
        executor.execute(address(usdc), AMOUNT, s, PROFIT);
        assertEq(usdc.balanceOf(next), PROFIT, "profit follows the new owner");
        assertEq(usdc.balanceOf(owner), 0);
    }

    function test_probe_ethIsOnlyRescuableByOwner() public {
        vm.deal(stranger, 1 ether);
        vm.prank(stranger);
        (bool sent,) = address(executor).call{value: 1 ether}("");
        assertFalse(sent, "plain transfers are refused");

        vm.deal(address(executor), 1 ether); // forced in
        vm.prank(stranger);
        vm.expectRevert(abi.encodeWithSelector(Ownable.OwnableUnauthorizedAccount.selector, stranger));
        executor.rescueEth(payable(stranger), 1 ether);

        address payable rejects = payable(address(new RejectsEth()));
        vm.startPrank(owner);
        vm.expectRevert(ArbExecutor.EthTransferFailed.selector);
        executor.rescueEth(rejects, 1 ether);

        vm.expectEmit(true, true, false, true, address(executor));
        emit ArbExecutor.Rescued(address(0), owner, 1 ether);
        executor.rescueEth(payable(owner), 1 ether);
        vm.stopPrank();
        assertEq(owner.balance, 1 ether);
    }
}
