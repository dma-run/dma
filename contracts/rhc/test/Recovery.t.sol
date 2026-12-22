// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture, PublicOrderSpecV2, Port, TestAsset} from "./LocalFixture.sol";
import {RejectNative, ForceNative} from "./LocalMarket.sol";
import {Underfunded} from "../src/PortFactory.sol";
import {InvalidSpec} from "../src/PortSpecLib.sol";
import {Ended, DeadlineNotReached, SweepNotAllowed, BadSecret, NativeTransferFailed} from "../src/Port.sol";

contract RecoveryTest is LocalFixture {
    // Compare each route on the same deposit before activation, with and without a pre-existing clone.
    enum Via {
        Factory,
        FactoryIdle,
        Direct
    }

    function testTinyAndUnderfundedMatrix() external {
        uint256[5] memory amounts = [uint256(0), 30_000, 50_000, 50_001, 13_969_999];
        for (uint256 i; i < amounts.length; ++i) {
            for (uint8 route; route < 3; ++route) {
                uint256 snap = vm.snapshotState();
                _underfunded(amounts[i], Via(route));
                assertTrue(vm.revertToStateAndDelete(snap));
            }
        }
    }

    function _prepare(PublicOrderSpecV2 memory s, Via route, uint256 amount) private returns (Port p) {
        p = Port(fund(s, amount));
        if (route != Via.Factory) {
            factory.sweep(s, address(assets[0]));
            assertStatus(p, Port.Status.IDLE, 0);
            assertEq(p.activePrincipal(), 0);
            assertEq(keccak256(abi.encode(p.getSpec())), keccak256(abi.encode(s)));
        }
    }

    function _underfunded(uint256 amount, Via route) private {
        PublicOrderSpecV2 memory s = order(52, 1, 1);
        s.minDepositTotal = 13_970_000;
        Port p = _prepare(s, route, amount);
        bool direct = route == Via.Direct;
        vm.expectRevert(Underfunded.selector);
        factory.activate(s);
        assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 0);
        uint256 fee = amount <= 50_000 ? 0 : 50_000;
        vm.expectRevert(BadSecret.selector);
        if (direct) p.cancel(0);
        else factory.cancel(s, 0);
        vm.expectRevert(DeadlineNotReached.selector);
        if (direct) p.refund();
        else factory.refund(s);
        if (route == Via.Factory) assertEq(address(p).code.length, 0);
        for (uint8 action; action < 4; ++action) {
            uint256 snap = vm.snapshotState();
            bool sweep = action > 1;
            if (action == 1 || action == 3) vm.warp(s.deadline);
            if (action == 2 && fee != 0) {
                vm.expectRevert(SweepNotAllowed.selector);
                vm.prank(OTHER);
                if (direct) p.sweep(address(usdg));
                else factory.sweep(s, address(usdg));
                assertEq(usdg.balanceOf(address(p)), amount);
                vm.prank(RETURN_TO);
            } else {
                vm.prank(OTHER);
            }
            if (action == 0) {
                if (direct) p.cancel(SECRET);
                else factory.cancel(s, SECRET);
            } else if (action == 1) {
                if (direct) p.refund();
                else factory.refund(s);
            } else {
                if (direct) p.sweep(address(usdg));
                else factory.sweep(s, address(usdg));
            }
            assertStatus(p, sweep ? Port.Status.IDLE : action == 0 ? Port.Status.CANCELLED : Port.Status.REFUNDED, 0);
            assertEq(usdg.balanceOf(OTHER), sweep ? 0 : fee);
            assertEq(usdg.balanceOf(RETURN_TO), amount - (sweep ? 0 : fee));
            assertEq(usdg.balanceOf(address(p)), 0);
            assertEq(usdg.balanceOf(address(factory)), 0);
            if (action == 2) {
                deposit(address(p), s.minDepositTotal);
                factory.activate(s);
                assertStatus(p, Port.Status.ACTIVE, 0);
            }
            assertTrue(vm.revertToStateAndDelete(snap));
        }
    }

    function testFundedIdleAndAfterExpiry() external {
        PublicOrderSpecV2 memory s = order(11, 1, 1);
        for (uint8 route; route < 3; ++route) {
            uint256 snap = vm.snapshotState();
            Port p = _prepare(s, Via(route), s.minDepositTotal);
            for (uint8 who; who < 2; ++who) {
                vm.expectRevert(SweepNotAllowed.selector);
                vm.prank(who == 0 ? RETURN_TO : OTHER);
                if (route == 2) p.sweep(address(usdg));
                else factory.sweep(s, address(usdg));
            }
            assertEq(usdg.balanceOf(address(p)), s.minDepositTotal);
            vm.warp(s.deadline);
            deposit(address(p), 1e6);
            vm.prank(OTHER);
            if (route == 2) p.sweep(address(usdg));
            else factory.sweep(s, address(usdg));
            assertStatus(p, Port.Status.IDLE, 0);
            assertEq(usdg.balanceOf(RETURN_TO), s.minDepositTotal + 1e6);
            assertEq(usdg.balanceOf(OTHER), 0);
            vm.expectRevert(Ended.selector);
            factory.activate(s);
            assertTrue(vm.revertToStateAndDelete(snap));
        }
    }

    function testActiveAndEveryTerminalState() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(14, 2, 1);
        Port p = activate(s, 14e6);
        deposit(address(p), 600);
        execute(p);
        for (uint8 end; end < 3; ++end) {
            for (uint8 direct; direct < 2; ++direct) {
                uint256 snap = vm.snapshotState();
                vm.warp(end == 2 ? s.deadline : p.nextDueAt());
                vm.expectRevert(SweepNotAllowed.selector);
                vm.prank(RETURN_TO);
                p.sweep(address(usdg));
                vm.expectRevert(SweepNotAllowed.selector);
                factory.sweep(s, address(usdg));
                vm.expectRevert(BadSecret.selector);
                p.cancel(bytes32(uint256(1)));
                vm.prank(OTHER);
                if (end == 0) {
                    p.burst();
                } else if (end == 1) {
                    if (direct == 1) p.cancel(SECRET);
                    else factory.cancel(s, SECRET);
                } else {
                    if (direct == 1) p.refund();
                    else factory.refund(s);
                }
                Port.Status status = Port.Status(end + 2);
                assertStatus(p, status, end == 0 ? 2 : 1);
                uint256 returned = end == 0 ? 600 : 6_950_600;
                assertEq(usdg.balanceOf(RETURN_TO), returned);
                assertEq(usdg.balanceOf(OTHER), 50_000);
                assertEq(usdg.balanceOf(KEEPER), 50_000);
                assertEq(usdg.balanceOf(address(p)), 0);
                assertEq(p.activePrincipal(), 13_900_000);
                vm.expectRevert(Ended.selector);
                factory.activate(s);
                vm.expectRevert(Ended.selector);
                p.burst();
                vm.expectRevert(Ended.selector);
                factory.cancel(s, SECRET);
                vm.expectRevert(Ended.selector);
                p.refund();
                deposit(address(p), 20e6);
                if (direct == 1) p.sweep(address(usdg));
                else factory.sweep(s, address(usdg));
                assertEq(usdg.balanceOf(RETURN_TO), returned + 20e6);
                assertEq(usdg.balanceOf(address(p)), 0);
                assertStatus(p, status, end == 0 ? 2 : 1);
                assertTrue(vm.revertToStateAndDelete(snap));
            }
        }
    }

    function testInvalidOrderFreeRecoveryOnly() external {
        for (uint8 action; action < 3; ++action) {
            PublicOrderSpecV2 memory s = order(action, 1, 11);
            Port p = Port(fund(s, 17e6));
            vm.expectRevert(InvalidSpec.selector);
            registry.announce(s);
            vm.expectRevert(InvalidSpec.selector);
            factory.activate(s);
            assertFalse(lens.getPortStatus(s).specValid);
            if (action == 1) vm.warp(s.deadline);
            vm.prank(OTHER);
            if (action == 0) factory.cancel(s, SECRET);
            if (action == 1) factory.refund(s);
            if (action == 2) factory.sweep(s, address(usdg));
            assertEq(usdg.balanceOf(OTHER), 0);
            assertEq(usdg.balanceOf(RETURN_TO), uint256(action + 1) * 17e6);
            assertEq(usdg.balanceOf(address(p)), 0);
            vm.expectRevert(Ended.selector);
            p.burst();
            vm.expectRevert(InvalidSpec.selector);
            factory.activate(s);
        }
    }

    function testRejectForeignRecovery() external {
        for (uint8 i; i < 5; ++i) {
            PublicOrderSpecV2 memory s = order(i, 1, 1);
            if (i == 0) s.version = 1;
            if (i == 1) s.chainId = 99901;
            if (i == 2) s.refundTo = address(0);
            if (i == 3) s.inputToken = address(latch);
            if (i == 4) vm.chainId(99901);
            address p = fund(s, 1e6);
            vm.expectRevert(InvalidSpec.selector);
            factory.sweep(s, address(usdg));
            vm.expectRevert(InvalidSpec.selector);
            factory.cancel(s, SECRET);
            vm.expectRevert(InvalidSpec.selector);
            factory.refund(s);
            assertEq(usdg.balanceOf(p), 1e6);
            assertEq(p.code.length, 0);
        }
    }

    function testStrayAssetsAllStates() external {
        for (uint8 i; i < 5; ++i) {
            PublicOrderSpecV2 memory s = order(i, 1, 1);
            Port p = Port(fund(s, 14e6));
            if (i != 0) factory.activate(s);
            if (i == 2) execute(p);
            if (i == 3) p.cancel(SECRET);
            if (i == 4) {
                vm.warp(s.deadline);
                p.refund();
            }
            uint256 balance = usdg.balanceOf(address(p));
            TestAsset wrong = assets[1];
            wrong.mint(address(p), 10_000);
            new ForceNative{value: 100}(payable(address(p)));
            wrong.configure(TestAsset.Behavior.False, 0);
            vm.expectRevert();
            factory.sweep(s, address(wrong));
            assertEq(wrong.balanceOf(address(p)), 10_000);
            wrong.configure(TestAsset.Behavior.Revert, 0);
            vm.expectRevert("transfer");
            factory.sweep(s, address(wrong));
            wrong.configure(TestAsset.Behavior.NoReturn, 0);
            factory.sweep(s, address(wrong));
            p.sweep(address(0));
            assertEq(wrong.balanceOf(RETURN_TO), uint256(i + 1) * 10_000);
            assertEq(RETURN_TO.balance, uint256(i + 1) * 100);
            assertEq(usdg.balanceOf(address(p)), balance);
            assertEq(address(p).balance, 0);
            assertStatus(p, Port.Status(i), i == 2 ? 1 : 0);
        }
        PublicOrderSpecV2 memory bad = order(9, 1, 1);
        bad.refundTo = address(new RejectNative());
        address target = predict(bad);
        new ForceNative{value: 1}(payable(target));
        vm.expectRevert(NativeTransferFailed.selector);
        factory.sweep(bad, address(0));
        assertEq(target.balance, 1);
        assertEq(target.code.length, 0);
    }
}
