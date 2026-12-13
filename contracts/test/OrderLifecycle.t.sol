// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture} from "./LocalFixture.sol";
import {LocalMarket, TestAsset, StateObserver, RejectNative, ForceNative} from "./LocalMarket.sol";
import {PortFactory, InvalidToken, UnauthorizedSetter, TokenAlreadySet, Underfunded, LatchMissing} from "../src/PortFactory.sol";
import {
    Port, Ended, BadSecret, NotDue, BelowFloor, SweepNotAllowed, DeadlineNotReached,
    NativeTransferFailed, UnauthorizedCallback, UnauthorizedFactory
} from "../src/Port.sol";
import {PortLens} from "../src/PortLens.sol";
import {PublicOrderSpec, InvalidSpec, ZeroMinOut, BudgetTooSmall} from "../src/PortSpecLib.sol";
import {IERC20} from "../src/TokenTransfer.sol";

contract OrderLifecycleTest is LocalFixture {
    function test_TokenlessSingleRunsAndAdvancedOrdersCannotActivate() public {
        Port port = activate(order(1, 1, 1));
        assertEq(execute(port)[0], 25e6);
        assertEq(uint8(port.status()), uint8(Port.Status.COMPLETED));

        PublicOrderSpec memory spec = order(2, 1, 1);
        port = activate(spec);
        port.cancel(SECRET);
        assertEq(uint8(port.status()), uint8(Port.Status.CANCELLED));

        spec = order(3, 1, 1);
        port = activate(spec);
        vm.warp(spec.deadline);
        port.refund();
        assertEq(uint8(port.status()), uint8(Port.Status.REFUNDED));
        usdc.mint(address(port), 42);
        port.sweep(address(usdc));
        assertEq(usdc.balanceOf(address(port)), 0);

        vm.expectRevert(LatchMissing.selector);
        factory.activate(order(4, 2, 1));
        vm.expectRevert(LatchMissing.selector);
        factory.activate(order(5, 1, 2));
    }

    function test_ActivationPrecedenceAndLatchCallCounts() public {
        PublicOrderSpec memory spec = order(1, 2, 1);
        spec.legs[0].minOutPerSlice = 0;
        spec.deadline = uint64(block.timestamp);
        vm.expectRevert(ZeroMinOut.selector);
        factory.activate(spec);
        spec.legs[0].minOutPerSlice = 1;
        vm.expectRevert(Ended.selector);
        factory.activate(spec);
        spec.deadline++;
        vm.expectRevert(LatchMissing.selector);
        factory.activate(spec);

        enableLatch();
        vm.prank(RECIPIENT);
        latch.transfer(KEEPER, 1);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(spec);
        vm.prank(KEEPER);
        latch.transfer(RECIPIENT, 1);
        vm.expectRevert(Underfunded.selector);
        factory.activate(spec);
        Port port = activate(spec);
        assertEq(port.nextDueAt(), block.timestamp);
        vm.expectRevert(Ended.selector);
        factory.activate(spec);
    }

    function test_SingleActivationReadsLatchZeroTimes() public {
        enableLatch();
        vm.expectCall(address(latch), abi.encodeCall(IERC20.balanceOf, (RECIPIENT)), 0);
        activate(order(1, 1, 1));
    }

    function test_AdvancedActivationReadsLatchExactlyOnce() public {
        enableLatch();
        vm.expectCall(address(latch), abi.encodeCall(IERC20.balanceOf, (RECIPIENT)), 1);
        activate(order(1, 2, 1));
    }

    function test_LatchMissingBeforeConnectionReadsBalanceZeroTimes() public {
        vm.expectCall(address(latch), abi.encodeCall(IERC20.balanceOf, (RECIPIENT)), 0);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(order(1, 2, 1));
    }

    function test_ActiveOrderNeverReadsLatchEligibilityAgain() public {
        enableLatch();
        Port cancelled = activate(order(1, 2, 1));
        PublicOrderSpec memory spec = order(2, 2, 1);
        Port expired = activate(spec);
        vm.prank(RECIPIENT);
        latch.transfer(KEEPER, THRESHOLD);
        vm.expectCall(address(latch), abi.encodeCall(IERC20.balanceOf, (RECIPIENT)), 0);
        execute(cancelled);
        cancelled.cancel(SECRET);
        cancelled.sweep(address(latch));
        vm.warp(spec.deadline);
        expired.refund();
    }

    function test_LatchAsOutputOnlyChecksReceiptAfterActivation() public {
        enableLatch();
        latch.mint(address(market), 1e28);
        PublicOrderSpec memory spec = order(1, 2, 1);
        spec.legs[0].token = address(latch);
        Port port = activate(spec);
        execute(port);
        uint256 held = latch.balanceOf(RECIPIENT);
        vm.prank(RECIPIENT);
        latch.transfer(KEEPER, held);
        vm.warp(port.nextDueAt());
        assertEq(execute(port)[0], 12_500_000);
        assertEq(uint8(port.status()), uint8(Port.Status.COMPLETED));
    }

    function test_TokenCanBeSetOnceAndConstructorCanPinIt() public {
        vm.prank(KEEPER);
        vm.expectRevert(UnauthorizedSetter.selector);
        factory.setToken(address(latch));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(address(0));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(address(usdc));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(KEEPER);
        vm.expectEmit(true, false, false, false, address(factory));
        emit PortFactory.TokenSet(address(latch));
        enableLatch();
        assertEq(factory.token(), address(latch));
        assertEq(factory.tokenSetter(), address(0));
        vm.expectRevert(UnauthorizedSetter.selector);
        factory.setToken(address(assets[0]));
        PortFactory pinned = new PortFactory(address(usdc), address(market), address(latch), THRESHOLD);
        assertEq(pinned.token(), address(latch));
        assertEq(pinned.tokenSetter(), address(0));
        vm.expectRevert(UnauthorizedSetter.selector);
        pinned.setToken(address(latch));
        vm.expectRevert(InvalidToken.selector);
        new PortFactory(address(usdc), address(market), address(usdc), THRESHOLD);
    }

    function test_ZeroAddressPrankReachesTokenAlreadySet() public {
        enableLatch();
        vm.prank(address(0));
        vm.expectRevert(TokenAlreadySet.selector);
        factory.setToken(address(latch));
    }

    function test_DeadlineAndRefundAtExactBoundary() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        address predicted = fund(spec, 25_250_000);
        vm.warp(spec.deadline - 1);
        Port port = Port(factory.activate(spec));
        assertEq(address(port), predicted);
        vm.expectRevert(DeadlineNotReached.selector);
        port.refund();
        execute(port);

        spec = order(2, 1, 1);
        port = activate(spec);
        vm.warp(spec.deadline);
        vm.expectRevert(Ended.selector);
        port.burst();
        port.refund();
        assertEq(uint8(port.status()), uint8(Port.Status.REFUNDED));

        spec = order(3, 1, 1);
        fund(spec, 25_250_000);
        vm.warp(spec.deadline);
        vm.expectRevert(Ended.selector);
        factory.activate(spec);
    }

    function test_TwentyFivePointTwentyFiveAllExitCounts() public {
        enableLatch();
        uint256[6] memory returned = [uint256(25_200_000), 20_150_000, 15_100_000, 10_050_000, 5_000_000, 0];
        for (uint256 mode; mode < 2; ++mode) {
            for (uint8 k; k <= 5; ++k) {
                PublicOrderSpec memory spec = order(uint64(1 + 6 * mode + k), 5, 1);
                uint256 refundBefore = usdc.balanceOf(RETURN_TO);
                uint256 feeBefore = usdc.balanceOf(KEEPER);
                uint256 boughtBefore = usdc.balanceOf(address(market));
                Port port = activate(spec);
                for (uint8 i; i < k; ++i) {
                    execute(port);
                    vm.warp(block.timestamp + spec.intervalSec);
                }
                if (k < 5) {
                    if (mode == 0) {
                        vm.prank(KEEPER);
                        factory.cancel(spec, SECRET);
                    } else {
                        vm.warp(spec.deadline);
                        vm.prank(KEEPER);
                        factory.refund(spec);
                    }
                }
                uint256 bought = usdc.balanceOf(address(market)) - boughtBefore;
                uint256 fee = usdc.balanceOf(KEEPER) - feeBefore;
                uint256 back = usdc.balanceOf(RETURN_TO) - refundBefore;
                assertEq(bought, uint256(k) * 5e6);
                assertEq(fee, (k == 5 ? k : k + 1) * uint256(50_000));
                assertEq(back, returned[k]);
                assertEq(bought + fee + back, 25_250_000);
                assertEq(usdc.balanceOf(address(port)), 0);
            }
        }
        PublicOrderSpec memory idle = order(17, 5, 1);
        fund(idle, 25_250_000);
        uint256 before = usdc.balanceOf(RETURN_TO);
        vm.prank(KEEPER);
        factory.cancel(idle, SECRET);
        assertEq(usdc.balanceOf(RETURN_TO) - before, 25_200_000);
    }

    function test_DelayedBurstDoesNotReleaseLaterBurstEarly() public {
        enableLatch();
        PublicOrderSpec memory spec = order(1, 5, 1);
        Port port = activate(spec);
        execute(port);
        uint256 due = port.nextDueAt();
        vm.warp(due - 1);
        vm.expectRevert(NotDue.selector);
        port.burst();
        vm.warp(due);
        LocalMarket.Route memory half;
        half.partialFill = true;
        market.configure(hop(spec.legs[0], true), half);
        vm.expectRevert(BelowFloor.selector);
        port.burst();
        vm.warp(due + 1_200);
        market.configure(hop(spec.legs[0], true), LocalMarket.Route(1, 0, 0, false, false));
        execute(port);
        assertEq(port.nextDueAt(), due + 2_400);
        vm.warp(due + 2_399);
        vm.expectRevert(NotDue.selector);
        port.burst();
        vm.warp(due + 2_400);
        execute(port);
        assertEq(port.done(), 3);
    }

    function test_OrderedRemainderAcrossLegsAndSlices() public {
        enableLatch();
        PublicOrderSpec memory spec = order(1, 2, 2);
        spec.principalTotal = 11;
        Port port = activate(spec);
        execute(port);
        vm.warp(port.nextDueAt());
        execute(port);
        assertEq(market.inputCount(), 4);
        assertEq(market.inputs(0), 2);
        assertEq(market.inputs(1), 3);
        assertEq(market.inputs(2), 3);
        assertEq(market.inputs(3), 3);
    }

    function test_BasketRollsBackEarlierLegsWhenOneMissesFloor() public {
        enableLatch();
        PublicOrderSpec memory spec = order(1, 1, 3);
        spec.legs[2].minOutPerSlice = 25e6;
        Port port = activate(spec);
        _assertFloorRollback(port);
        for (uint256 i; i < 3; ++i) assertEq(assets[i].balanceOf(RECIPIENT), 0);
        assertEq(market.inputCount(), 0);
    }

    function test_PartialFillsAndSignedOutputBoundariesRollBack() public {
        Port port = activate(order(1, 1, 1));
        PublicOrderSpec memory spec = port.getSpec();
        for (uint256 i; i < 2; ++i) {
            market.configure(hop(spec.legs[0], i == 1), LocalMarket.Route(1, 0, 0, true, false));
            _assertFloorRollback(port);
            market.configure(hop(spec.legs[0], i == 1), LocalMarket.Route(1, 0, 25e6, false, false));
            _assertFloorRollback(port);
            market.configure(hop(spec.legs[0], i == 1), LocalMarket.Route(1, 0, 25e6 + 1, false, false));
            _assertFloorRollback(port);
            market.configure(hop(spec.legs[0], i == 1), LocalMarket.Route(1, 0, 0, false, false));
        }
        market.configure(hop(spec.legs[0], true), LocalMarket.Route(1, 1, 0, false, false));
        _assertFloorRollback(port);
        market.configure(hop(spec.legs[0], true), LocalMarket.Route(1, 0, 0, false, true));
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "swap"));
        port.burst();
        assertEq(port.done(), 0);
    }

    function test_ActualReceiptChecksDecreaseAndFeeOnTransfer() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        spec.legs[0].minOutPerSlice = 24e6;
        Port port = activate(spec);
        assets[0].mint(RECIPIENT, 1);
        assets[0].configure(TestAsset.Behavior.BurnRecipient, 0);
        _assertFloorRollback(port);
        assertEq(assets[0].balanceOf(RECIPIENT), 1);
        assets[0].configure(TestAsset.Behavior.Standard, 500);
        _assertFloorRollback(port);
        assets[0].configure(TestAsset.Behavior.Standard, 200);
        assertEq(execute(port)[0], 24_500_000);
        assertEq(assets[0].balanceOf(RECIPIENT), 24_500_001);
    }

    function test_TokenReturnFormsAndEffectsBeforeTransfer() public {
        Port port = activate(order(1, 1, 1));
        assets[0].configure(TestAsset.Behavior.False, 0);
        vm.expectRevert(bytes(""));
        port.burst();
        assertEq(port.done(), 0);
        assertEq(assets[0].balanceOf(RECIPIENT), 0);
        assets[0].configure(TestAsset.Behavior.Revert, 0);
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "transfer"));
        port.burst();
        assertEq(port.done(), 0);
        StateObserver observer = new StateObserver(port, 1, uint64(block.timestamp), Port.Status.COMPLETED, address(0), "");
        assets[0].configure(TestAsset.Behavior.NoReturn, 0);
        assets[0].onTransfer(address(observer), abi.encodeCall(observer.onSwap, ()));
        assertEq(execute(port)[0], 25e6);
        assertEq(port.done(), 1);
    }

    function test_TokenAndHookReentrancyRevertsAndRollsBackEffects() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        Port port = activate(spec);
        bytes[] memory attacks = new bytes[](7);
        attacks[0] = abi.encodeCall(port.burst, ());
        attacks[1] = abi.encodeCall(port.cancel, (SECRET));
        attacks[2] = abi.encodeCall(port.refund, ());
        attacks[3] = abi.encodeCall(port.sweep, (address(assets[1])));
        attacks[4] = abi.encodeCall(factory.cancel, (spec, SECRET));
        attacks[5] = abi.encodeCall(factory.refund, (spec));
        attacks[6] = abi.encodeCall(factory.sweep, (spec, address(assets[1])));
        for (uint256 i; i < attacks.length; ++i) {
            StateObserver observer = new StateObserver(
                port, 1, uint64(block.timestamp), Port.Status.COMPLETED, i < 4 ? address(port) : address(factory), attacks[i]
            );
            assets[0].onTransfer(address(observer), abi.encodeCall(observer.onSwap, ()));
            vm.expectRevert(abi.encodeWithSignature("Error(string)", "nested call"));
            port.burst();
            assertEq(port.done(), 0);
            assertEq(port.lastBurstAt(), 0);
            assertEq(usdc.balanceOf(address(port)), 25_250_000);
        }
        assets[0].onTransfer(address(0), "");
        spec = order(2, 1, 1);
        address predictedHook = vm.computeCreateAddress(address(this), vm.getNonce(address(this)));
        spec.legs[0].hooks2 = predictedHook;
        (address target,) = factory.predictPort(spec);
        StateObserver callback = new StateObserver(
            Port(target), 1, uint64(block.timestamp), Port.Status.COMPLETED, target, abi.encodeCall(port.burst, ())
        );
        assertEq(address(callback), predictedHook);
        port = activate(spec);
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "nested call"));
        port.burst();
        assertEq(port.done(), 0);
    }

    function test_ImplementationAndCloneAuthorization() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        Port[2] memory targets = [Port(factory.portImpl()), activate(spec)];
        for (uint256 i; i < targets.length; ++i) {
            Port p = targets[i];
            vm.expectRevert(UnauthorizedCallback.selector);
            p.unlockCallback("");
            vm.expectRevert(UnauthorizedFactory.selector);
            p.initializeActive(bytes32(0), spec);
            vm.expectRevert(UnauthorizedFactory.selector);
            p.initializeIdle(bytes32(0), RETURN_TO, 0, 0, bytes32(0), 0, 0, false);
            vm.expectRevert(UnauthorizedFactory.selector);
            p.cancelFromFactory(SECRET, KEEPER);
            vm.expectRevert(UnauthorizedFactory.selector);
            p.refundFromFactory(KEEPER);
            vm.expectRevert(UnauthorizedFactory.selector);
            p.sweepFromFactory(address(usdc));
        }
        Port impl = targets[0];
        vm.expectRevert(Ended.selector);
        impl.burst();
        vm.expectRevert(Ended.selector);
        impl.cancel(SECRET);
        vm.expectRevert(Ended.selector);
        impl.refund();
        vm.expectRevert(Ended.selector);
        impl.sweep(address(usdc));
        vm.prank(address(factory));
        vm.expectRevert(Ended.selector);
        targets[1].initializeActive(bytes32(0), spec);
        vm.prank(address(factory));
        vm.expectRevert(Ended.selector);
        targets[1].initializeIdle(bytes32(0), RETURN_TO, 0, 0, bytes32(0), 0, 0, false);
    }

    function test_SealingBeforeDepositAndFailedLeftoverDeployment() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        address account = predict(spec);
        vm.expectRevert(BadSecret.selector);
        factory.cancel(spec, bytes32(0));
        assertEq(account.code.length, 0);
        vm.expectRevert(DeadlineNotReached.selector);
        factory.refund(spec);
        assertEq(account.code.length, 0);
        factory.cancel(spec, SECRET);
        assertEq(uint8(Port(account).status()), uint8(Port.Status.CANCELLED));
        fund(spec, 25_250_000);
        vm.expectRevert(Ended.selector);
        factory.activate(spec);
        factory.sweep(spec, address(usdc));
        assertEq(usdc.balanceOf(RETURN_TO), 25_250_000);
    }

    function test_IdleBecomesActiveAndExcessAndCompletionReturnImmediately() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        spec.cancelOrRefundFee = 80_000;
        address account = factory.sweep(spec, address(assets[1]));
        assertEq(uint8(Port(account).status()), uint8(Port.Status.IDLE));
        fund(spec, 30e6);
        (, bytes32 salt) = factory.predictPort(spec);
        vm.expectEmit(true, true, false, true, address(factory));
        emit PortFactory.PortActivated(account, salt, spec, 4_750_000);
        assertEq(factory.activate(spec), account);
        assertEq(usdc.balanceOf(RETURN_TO), 4_750_000);
        vm.expectEmit(true, true, false, true, account);
        emit Port.Swept(address(usdc), RETURN_TO, 200_000);
        execute(Port(account));
        assertEq(usdc.balanceOf(RETURN_TO), 4_950_000);
        assertEq(usdc.balanceOf(account), 0);
    }

    function test_ExactIdleFeeCapsAndMisfundedInvalidSpecs() public {
        for (uint256 n; n < 8; ++n) {
            PublicOrderSpec memory spec = order(uint64(n), 1, 1);
            uint256 amount = 30_000;
            uint256 fee = 30_000;
            if (n >= 2 && n <= 6) {
                spec.execFeePerSlice = 0;
                spec.feeBudgetTotal = 20_000;
                fee = 20_000;
                if (n <= 4) amount = 25_020_000;
                if (n == 4) fee = 0;
                vm.expectRevert(BudgetTooSmall.selector);
                registry.announce(spec);
                vm.expectRevert(BudgetTooSmall.selector);
                factory.activate(spec);
            } else if (n == 7) {
                spec.legs[0].minOutPerSlice = 0;
                amount = 25_250_000;
                fee = 0;
                vm.expectRevert(ZeroMinOut.selector);
                registry.announce(spec);
                vm.expectRevert(ZeroMinOut.selector);
                factory.activate(spec);
            }
            address account = fund(spec, amount);
            uint256 oldFee = usdc.balanceOf(KEEPER);
            uint256 oldRefund = usdc.balanceOf(RETURN_TO);
            vm.startPrank(KEEPER);
            if (n == 4 || n == 7) factory.sweep(spec, address(usdc));
            else if (n % 2 == 0) factory.cancel(spec, SECRET);
            else {
                vm.warp(spec.deadline);
                factory.refund(spec);
            }
            vm.stopPrank();
            assertEq(usdc.balanceOf(KEEPER) - oldFee, fee);
            assertEq(usdc.balanceOf(RETURN_TO) - oldRefund, amount - fee);
            assertEq(usdc.balanceOf(account), 0);
        }
        PublicOrderSpec memory invalid = order(9, 1, 1);
        invalid.refundTo = address(0);
        vm.expectRevert(InvalidSpec.selector);
        factory.cancel(invalid, SECRET);
        invalid.refundTo = RETURN_TO;
        invalid.inputToken = address(assets[0]);
        vm.expectRevert(InvalidSpec.selector);
        factory.sweep(invalid, address(usdc));
    }

    function test_SweepMatrixAndProfileStates() public {
        enableLatch();
        vm.deal(address(this), 10 ether);
        for (uint8 row; row < 8; ++row) _sweepRow(row);
        address[] memory accounts = new address[](2);
        accounts[0] = RETURN_TO;
        accounts[1] = address(market);
        PortLens.PortSummary[] memory summaries = lens.getPortsBatch(accounts);
        assertFalse(summaries[0].isPort);
        assertFalse(summaries[1].isPort);
        assertGt(summaries[0].usdcBalance, 0);
    }

    function _sweepRow(uint8 row) private {
        PublicOrderSpec memory spec = order(row, 1, 1);
        address account = predict(spec);
        assertEq(lens.getPortStatus(spec).state, 0);
        if (row > 0) factory.sweep(spec, address(0));
        if (row == 3) {
            spec.legs[0].minOutPerSlice = 0;
            account = factory.sweep(spec, address(0));
        }
        fund(spec, row < 2 ? 10 : 25_250_000);
        if (row >= 4) factory.activate(spec);
        if (row == 5) execute(Port(account));
        if (row == 6) factory.cancel(spec, SECRET);
        if (row == 7) {
            vm.warp(spec.deadline);
            factory.refund(spec);
        }
        if (row >= 5) fund(spec, 100);
        uint8 state = row == 2 ? 1 : (row >= 4 ? row - 2 : 0);
        PortLens.PortSnapshot memory snap = lens.getPortStatus(spec);
        assertEq(snap.state, state);
        assertFalse(snap.latchRequired);
        assertTrue(snap.latchSatisfied);
        assertEq(snap.nextDueAt, row == 4 ? block.timestamp : 0);
        uint256 before = usdc.balanceOf(RETURN_TO);
        uint256 amount = usdc.balanceOf(account);
        if (row == 2 || row == 4) {
            vm.expectRevert(SweepNotAllowed.selector);
            factory.sweep(spec, address(usdc));
            assertEq(usdc.balanceOf(account), amount);
        } else {
            factory.sweep(spec, address(usdc));
            assertEq(usdc.balanceOf(RETURN_TO) - before, amount);
        }
        assets[1].mint(account, 17);
        before = assets[1].balanceOf(RETURN_TO);
        factory.sweep(spec, address(assets[1]));
        assertEq(assets[1].balanceOf(RETURN_TO) - before, 17);
        new ForceNative{value: 18}(payable(account));
        before = RETURN_TO.balance;
        factory.sweep(spec, address(0));
        assertEq(RETURN_TO.balance - before, 18);
    }

    function test_NativePrefundAndZeroToRejectingReceiver() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        spec.refundTo = address(new RejectNative());
        address account = predict(spec);
        vm.expectEmit(true, true, false, true, account);
        emit Port.Swept(address(0), spec.refundTo, 0);
        factory.sweep(spec, address(0));
        assertEq(uint8(Port(account).status()), uint8(Port.Status.IDLE));

        spec.nonce++;
        account = predict(spec);
        vm.deal(address(this), 1 ether);
        (bool success,) = account.call{value: 10}("");
        assertTrue(success);
        assertEq(account.code.length, 0);
        vm.expectRevert(NativeTransferFailed.selector);
        factory.sweep(spec, address(0));
        assertEq(account.code.length, 0);
        assertEq(account.balance, 10);

        spec.refundTo = RETURN_TO;
        account = predict(spec);
        (success,) = account.call{value: 10}("");
        assertTrue(success);
        factory.sweep(spec, address(0));
        assertEq(RETURN_TO.balance, 10);
        assets[1].configure(TestAsset.Behavior.Revert, 0);
        vm.expectCall(address(assets[1]), abi.encodeCall(IERC20.transfer, (RETURN_TO, 0)), 0);
        factory.sweep(spec, address(assets[1]));
    }

    function test_UncreatedPortSweepsEachAssetIncludingTheirPrefunds() public {
        vm.deal(address(this), 1 ether);
        for (uint64 n; n < 3; ++n) {
            PublicOrderSpec memory spec = order(n, 1, 1);
            address account = predict(spec);
            address asset = n == 0 ? address(usdc) : n == 1 ? address(assets[1]) : address(0);
            if (n == 0) fund(spec, 17);
            else if (n == 1) assets[1].mint(account, 17);
            else {
                (bool success,) = account.call{value: 17}("");
                assertTrue(success);
            }
            assertEq(account.code.length, 0);
            vm.expectEmit(true, true, false, true, account);
            emit Port.Swept(asset, RETURN_TO, 17);
            assertEq(factory.sweep(spec, asset), account);
            assertEq(uint8(Port(account).status()), uint8(Port.Status.IDLE));
        }
        assertEq(usdc.balanceOf(RETURN_TO), 17);
        assertEq(assets[1].balanceOf(RETURN_TO), 17);
        assertEq(RETURN_TO.balance, 17);
    }

    function test_UnsafeAssetTransfersRollBackRecoveryAndSafeNoReturnSucceeds() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        address account = predict(spec);
        TestAsset asset = assets[2];
        asset.mint(account, 17);
        asset.configure(TestAsset.Behavior.False, 0);
        vm.expectRevert(bytes(""));
        factory.sweep(spec, address(asset));
        assertEq(account.code.length, 0);
        assertEq(asset.balanceOf(account), 17);
        asset.configure(TestAsset.Behavior.Revert, 0);
        vm.expectRevert(abi.encodeWithSignature("Error(string)", "transfer"));
        factory.sweep(spec, address(asset));
        assertEq(account.code.length, 0);
        assertEq(asset.balanceOf(account), 17);
        asset.configure(TestAsset.Behavior.NoReturn, 0);
        factory.sweep(spec, address(asset));
        assertEq(asset.balanceOf(RETURN_TO), 17);
        assertEq(asset.balanceOf(account), 0);
    }

    function test_ZeroMinOutWrongDepositAlsoReturnsThroughCancelAndRefund() public {
        for (uint64 n; n < 2; ++n) {
            PublicOrderSpec memory spec = order(n, 1, 1);
            spec.legs[0].minOutPerSlice = 0;
            fund(spec, 25_250_000);
            if (n == 0) {
                vm.prank(KEEPER);
                factory.cancel(spec, SECRET);
            } else {
                vm.warp(spec.deadline);
                vm.prank(KEEPER);
                factory.refund(spec);
            }
        }
        assertEq(usdc.balanceOf(RETURN_TO), 50_400_000);
        assertEq(usdc.balanceOf(KEEPER), 100_000);
    }

    function test_ProfileDesignatorAndLatchState() public {
        address target = address(0xaabb);
        address delegate = address(assets[0]);
        vm.etch(target, abi.encodePacked(hex"ef0100", delegate));
        vm.deal(target, 7);
        usdc.mint(target, 8);
        latch.mint(target, 9);
        (uint256 size, bool is7702, address actual, uint256 native, uint256 dollars, uint256 dma) =
            lens.getAddressProfile(target);
        assertEq(size, 23);
        assertTrue(is7702);
        assertEq(actual, delegate);
        assertEq(native, 7);
        assertEq(dollars, 8);
        assertEq(dma, 0);
        PublicOrderSpec memory spec = order(1, 2, 1);
        fund(spec, 25_250_000);
        PortLens.PortSnapshot memory snap = lens.getPortStatus(spec);
        assertEq(snap.state, 1);
        assertTrue(snap.latchRequired);
        assertFalse(snap.latchSatisfied);
        enableLatch();
        (,,,,,dma) = lens.getAddressProfile(target);
        assertEq(dma, 9);
        assertTrue(lens.getPortStatus(spec).latchSatisfied);
        (size, is7702, actual,,,) = lens.getAddressProfile(RETURN_TO);
        assertEq(size, 0);
        assertFalse(is7702);
        assertEq(actual, address(0));
        (size, is7702, actual,,,) = lens.getAddressProfile(delegate);
        assertGt(size, 23);
        assertFalse(is7702);
        assertEq(actual, address(0));
    }

    function test_ClosedPortsRejectSecondExitsAndDirectCancelChecksSecret() public {
        PublicOrderSpec memory spec = order(901, 1, 1);
        Port port = activate(spec);
        uint256 balance = usdc.balanceOf(address(port));
        vm.prank(KEEPER);
        vm.expectRevert(BadSecret.selector);
        port.cancel(bytes32(0));
        assertEq(uint8(port.status()), uint8(Port.Status.ACTIVE));
        assertEq(usdc.balanceOf(address(port)), balance);
        port.cancel(SECRET);
        usdc.mint(address(port), 7);
        vm.warp(spec.deadline);
        _assertClosedExitsEnded(spec, port, Port.Status.CANCELLED);

        spec = order(902, 1, 1);
        port = activate(spec);
        execute(port);
        usdc.mint(address(port), 7);
        vm.warp(spec.deadline);
        _assertClosedExitsEnded(spec, port, Port.Status.COMPLETED);

        spec = order(903, 1, 1);
        port = activate(spec);
        vm.warp(spec.deadline);
        port.refund();
        usdc.mint(address(port), 7);
        _assertClosedExitsEnded(spec, port, Port.Status.REFUNDED);

        spec = order(904, 2, 1);
        factory.cancel(spec, SECRET);
        assertEq(factory.token(), address(0));
        assertEq(usdc.balanceOf(predict(spec)), 0);
        vm.expectRevert(Ended.selector);
        factory.activate(spec);
    }

    function _assertClosedExitsEnded(PublicOrderSpec memory spec, Port port, Port.Status closed) private {
        assertEq(uint8(port.status()), uint8(closed));
        uint256 balance = usdc.balanceOf(address(port));
        uint256 back = usdc.balanceOf(RETURN_TO);
        uint256 fees = usdc.balanceOf(KEEPER);
        vm.startPrank(KEEPER);
        vm.expectRevert(Ended.selector);
        port.cancel(SECRET);
        vm.expectRevert(Ended.selector);
        port.refund();
        vm.expectRevert(Ended.selector);
        factory.cancel(spec, SECRET);
        vm.expectRevert(Ended.selector);
        factory.refund(spec);
        vm.stopPrank();
        assertEq(uint8(port.status()), uint8(closed));
        assertEq(usdc.balanceOf(address(port)), balance);
        assertEq(usdc.balanceOf(RETURN_TO), back);
        assertEq(usdc.balanceOf(KEEPER), fees);
    }

    function _assertFloorRollback(Port port) private {
        uint256 balance = usdc.balanceOf(address(port));
        uint256 fees = usdc.balanceOf(KEEPER);
        uint64 last = port.lastBurstAt();
        uint8 count = port.done();
        vm.prank(KEEPER);
        vm.expectRevert(BelowFloor.selector);
        port.burst();
        assertEq(usdc.balanceOf(address(port)), balance);
        assertEq(usdc.balanceOf(KEEPER), fees);
        assertEq(port.done(), count);
        assertEq(port.lastBurstAt(), last);
    }
}
