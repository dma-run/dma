// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {
    LocalFixture,
    PublicOrderSpecV2,
    Port,
    PortLens,
    PortFactory,
    KeeperExecutor,
    TestAsset
} from "./LocalFixture.sol";
import {LatchMissing, InvalidToken, UnauthorizedSetter} from "../src/PortFactory.sol";
import {InvalidSpec} from "../src/PortSpecLib.sol";
import {
    Ended,
    UnauthorizedCallback,
    UnauthorizedFactory,
    BelowFloor,
    NotDue,
    DeadlineNotReached
} from "../src/Port.sol";

contract PermissionsTest is LocalFixture {
    function testConstructorAndOneTimeToken() external {
        assertEq(factory.token(), address(0));
        assertEq(factory.tokenSetter(), address(this));
        vm.expectRevert(InvalidSpec.selector);
        new PortFactory(address(usdg), address(market), address(0), 0);
        vm.expectRevert(InvalidToken.selector);
        new PortFactory(address(usdg), address(market), address(usdg), THRESHOLD);
        vm.prank(OTHER);
        vm.expectRevert(UnauthorizedSetter.selector);
        factory.setToken(address(latch));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(address(0));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(address(usdg));
        vm.expectRevert(InvalidToken.selector);
        factory.setToken(OTHER);
        factory.setToken(address(latch));
        assertEq(factory.token(), address(latch));
        assertEq(factory.tokenSetter(), address(0));
        vm.expectRevert(UnauthorizedSetter.selector);
        factory.setToken(address(assets[0]));
        PortFactory ready = new PortFactory(address(usdg), address(market), address(latch), 1);
        assertEq(ready.token(), address(latch));
        assertEq(ready.tokenSetter(), address(0));
        vm.expectRevert(UnauthorizedSetter.selector);
        ready.setToken(address(latch));
    }

    function testOneByOneNeverReadsLatch() external {
        execute(activate(order(1, 1, 1), 14e6));
        factory.setToken(address(latch));
        vm.mockCallRevert(
            address(latch), abi.encodeWithSignature("balanceOf(address)", RECIPIENT), abi.encode("failed")
        );
        PublicOrderSpecV2 memory s = order(2, 1, 1);
        assertTrue(lens.getPortStatus(s).latchSatisfied);
        execute(activate(s, 14e6));
        vm.expectRevert();
        lens.getAddressProfile(RECIPIENT);
        vm.mockCallRevert(address(usdg), abi.encodeWithSignature("balanceOf(address)", OTHER), abi.encode("failed"));
        address[] memory batch = new address[](1);
        batch[0] = OTHER;
        vm.expectRevert();
        lens.getPortsBatch(batch);
    }

    function testLatchOnceAndAtomicOwnership() external {
        PublicOrderSpecV2 memory basket = order(1, 1, 2);
        PublicOrderSpecV2 memory ladder = order(2, 2, 1);
        address a = fund(basket, 14e6);
        address b = fund(ladder, 14e6);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(basket);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(ladder);
        assertFalse(lens.getPortStatus(ladder).latchSatisfied);
        assertEq(lens.getPortStatus(basket).nextRequiredOuts.length, 2);
        factory.setToken(address(latch));
        vm.prank(RECIPIENT);
        assertTrue(latch.transfer(KEEPER, 1));
        vm.expectRevert(LatchMissing.selector);
        factory.activate(basket);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(ladder);
        vm.prank(KEEPER);
        assertTrue(latch.transfer(RECIPIENT, 1));
        vm.expectRevert(KeeperExecutor.NotOwner.selector);
        executor.activateAndBurst(ladder);
        assertEq(b.code.length, 0);
        vm.expectCall(address(latch), abi.encodeWithSignature("balanceOf(address)", RECIPIENT), uint64(2));
        vm.prank(KEEPER);
        (address actual, uint256[] memory outputs) = executor.activateAndBurst(ladder);
        assertEq(actual, b);
        assertEq(outputs[0], 6_950_000);
        assertEq(usdg.balanceOf(address(executor)), 50_000);
        vm.expectRevert(KeeperExecutor.NotOwner.selector);
        executor.withdraw(OTHER, 1);
        vm.prank(KEEPER);
        executor.withdraw(KEEPER, 50_000);
        assertEq(usdg.balanceOf(KEEPER), 50_000);
        assertEq(usdg.balanceOf(address(executor)), 0);
        vm.prank(OTHER);
        assertEq(factory.activate(basket), a);
        vm.prank(RECIPIENT);
        assertTrue(latch.transfer(OTHER, THRESHOLD));
        assertTrue(lens.getPortStatus(basket).latchSatisfied);
        execute(Port(a));
        vm.warp(Port(b).nextDueAt());
        vm.prank(OTHER);
        Port(b).burst();
        assertEq(usdg.balanceOf(OTHER), 50_000);
        assertTrue(lens.getPortStatus(ladder).latchSatisfied);
        assertStatus(Port(b), Port.Status.COMPLETED, 2);
    }

    function testNoFactoryOrManagerImpersonation() external {
        Port implementation = Port(factory.portImpl());
        vm.expectRevert(Ended.selector);
        implementation.burst();
        vm.expectRevert(Ended.selector);
        implementation.refund();
        vm.expectRevert(Ended.selector);
        implementation.cancel(SECRET);
        vm.expectRevert(Ended.selector);
        implementation.sweep(address(usdg));
        PublicOrderSpecV2 memory s = order(4, 1, 1);
        Port p = activate(s, 14e6);
        vm.expectRevert(UnauthorizedFactory.selector);
        p.initializeActive(0, s, 1000, 0);
        vm.expectRevert(UnauthorizedFactory.selector);
        p.initializeIdle(0, s, true);
        vm.expectRevert(UnauthorizedFactory.selector);
        p.cancelFromFactory(SECRET, OTHER);
        vm.expectRevert(UnauthorizedFactory.selector);
        p.refundFromFactory(OTHER);
        vm.expectRevert(UnauthorizedFactory.selector);
        p.sweepFromFactory(address(usdg), RETURN_TO);
        vm.expectRevert(UnauthorizedCallback.selector);
        p.unlockCallback(abi.encode(13_950_000));
        vm.prank(address(market));
        vm.expectRevert(UnauthorizedCallback.selector);
        p.unlockCallback(abi.encode(13_950_000));
        vm.prank(address(factory));
        vm.expectRevert(Ended.selector);
        p.initializeIdle(0, s, true);
        vm.prank(address(factory));
        vm.expectRevert(Ended.selector);
        p.initializeActive(0, s, 0, 0);
        assertStatus(p, Port.Status.ACTIVE, 0);
    }

    function testUnlockAndTokenReentrancyRollback() external {
        PublicOrderSpecV2 memory s = order(5, 1, 1);
        Port p = activate(s, 14e6);
        market.configureCallback(true, false, false);
        vm.expectRevert(UnauthorizedCallback.selector);
        p.burst();
        market.configureCallback(false, true, false);
        vm.expectRevert(UnauthorizedCallback.selector);
        p.burst();
        market.configureCallback(false, false, true);
        vm.expectRevert(BelowFloor.selector);
        p.burst();
        market.configureCallback(false, false, false);
        assets[0].onTransfer(address(p), abi.encodeCall(p.burst, ()));
        vm.expectRevert();
        p.burst();
        assets[0].onTransfer(address(factory), abi.encodeCall(factory.cancel, (s, SECRET)));
        vm.expectRevert();
        p.burst();
        assets[0].onTransfer(address(0), "");
        usdg.onTransfer(address(p), abi.encodeCall(p.cancel, (SECRET)));
        vm.expectRevert();
        p.cancel(SECRET);
        assertStatus(p, Port.Status.ACTIVE, 0);
        assertEq(assets[0].balanceOf(RECIPIENT), 0);
        assertEq(usdg.balanceOf(address(p)), 14e6);
        assertEq(usdg.balanceOf(address(market)), 0);
        assertEq(market.unlocks(), 0);
        usdg.onTransfer(address(0), "");
        p.burst();
        assertStatus(p, Port.Status.COMPLETED, 1);
    }

    function testAtomicIdleRollbackThenThirdPartyActivation() external {
        PublicOrderSpecV2 memory s = order(10, 1, 1);
        Port p = Port(fund(s, 14e6 + 20));
        factory.sweep(s, address(0));
        market.quote(targetPool(s.legs[0]), 13_949_999);
        vm.prank(KEEPER);
        vm.expectRevert(BelowFloor.selector);
        executor.activateAndBurst(s);
        assertStatus(p, Port.Status.IDLE, 0);
        assertEq(p.activePrincipal(), 0);
        assertEq(p.activatedAt(), 0);
        assertEq(usdg.balanceOf(address(p)), 14e6 + 20);
        assertEq(usdg.balanceOf(RETURN_TO), 0);
        vm.prank(OTHER);
        factory.activate(s);
        assertEq(usdg.balanceOf(RETURN_TO), 20);
        vm.prank(KEEPER);
        vm.expectRevert(Ended.selector);
        executor.activateAndBurst(s);
        vm.warp(block.timestamp + 1 hours);
        market.quote(targetPool(s.legs[0]), 13_950_000);
        execute(p);
        assertEq(usdg.balanceOf(KEEPER), 50_000);
    }

    function testClockUsesLastSuccessOnly() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(5, 3, 1);
        Port p = activate(s, 14e6);
        assertEq(p.nextDueAt(), p.activatedAt());
        vm.warp(block.timestamp + 1000);
        p.burst();
        uint64 first = p.lastBurstAt();
        assertEq(p.nextDueAt(), first + 60);
        vm.warp(first + 59);
        vm.expectRevert(NotDue.selector);
        p.burst();
        assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 1);
        vm.warp(first + 60);
        market.quote(targetPool(s.legs[0]), 1);
        vm.expectRevert(BelowFloor.selector);
        p.burst();
        assertEq(p.lastBurstAt(), first);
        market.quote(targetPool(s.legs[0]), 0);
        p.burst();
        assertEq(p.nextDueAt(), first + 120);
        vm.warp(s.deadline - 1);
        vm.expectRevert(DeadlineNotReached.selector);
        p.refund();
        uint256 snap = vm.snapshotState();
        p.burst();
        assertStatus(p, Port.Status.COMPLETED, 3);
        assertTrue(vm.revertToStateAndDelete(snap));
        vm.warp(s.deadline);
        assertTrue(lens.getPortStatus(s).expired);
        assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 0);
        vm.expectRevert(Ended.selector);
        p.burst();
        vm.warp(s.deadline + 1);
        vm.expectRevert(Ended.selector);
        p.burst();
        p.refund();
        assertStatus(p, Port.Status.REFUNDED, 2);
    }

    function testDueSaturation() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(5, 2, 1);
        s.deadline = type(uint64).max;
        vm.warp(s.deadline - 2);
        Port p = activate(s, 14e6);
        p.burst();
        assertEq(p.nextDueAt(), s.deadline);
        vm.warp(s.deadline - 1);
        vm.expectRevert(NotDue.selector);
        p.burst();
        assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 0);
        vm.warp(s.deadline);
        vm.expectRevert(Ended.selector);
        p.burst();
        p.refund();
        assertEq(p.nextDueAt(), 0);
    }
}
