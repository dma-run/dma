// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture, PublicOrderSpecV2, Port, PortLens} from "./LocalFixture.sol";
import {Underfunded} from "../src/PortFactory.sol";
import {BelowFloor} from "../src/Port.sol";

contract FundingTest is LocalFixture {
    function testOneTransferAndOneRawUnitBelowFloor() external {
        _atBoundary(13_974_210, 13_924_210, 81907117647058823530);
    }

    function _atBoundary(uint256 arrived, uint128 principal, uint256 need) private {
        PublicOrderSpecV2 memory s = order(1, 1, 1);
        s.minDepositTotal = 13_970_000;
        s.legs[0].maxPriceX36 = 170_000 * 1e18;
        address p = fund(s, arrived);
        PortLens.PortSnapshot memory preview = lens.getPortStatus(s);
        assertEq(preview.activePrincipal, 0);
        assertEq(preview.nextRequiredOuts[0], need);
        market.quote(targetPool(s.legs[0]), need - 1);
        vm.expectRevert(BelowFloor.selector);
        vm.prank(KEEPER);
        executor.activateAndBurst(s);
        assertEq(p.code.length, 0);
        assertEq(usdg.balanceOf(p), arrived);
        assertEq(usdg.balanceOf(RETURN_TO), 0);
        assertEq(usdg.balanceOf(address(executor)), 0);
        assertEq(usdg.balanceOf(address(market)), 0);
        assertEq(assets[0].balanceOf(RECIPIENT), 0);
        for (uint256 extra; extra < 2; ++extra) {
            uint256 snap = vm.snapshotState();
            market.quote(targetPool(s.legs[0]), need + extra);
            Port port = Port(factory.activate(s));
            assertEq(address(port), p);
            assertEq(port.activePrincipal(), principal);
            assertEq(usdg.balanceOf(RETURN_TO), arrived - principal - 50_000);
            assertEq(usdg.balanceOf(p), uint256(principal) + 50_000);
            assertEq(lens.getPortStatus(s).nextRequiredOuts[0], need);
            assertEq(execute(port)[0], need + extra);
            assertStatus(port, Port.Status.COMPLETED, 1);
            assertEq(port.activePrincipal(), principal);
            assertEq(usdg.balanceOf(KEEPER), 50_000);
            assertEq(usdg.balanceOf(p), 0);
            assertEq(usdg.balanceOf(address(market)), principal);
            assertEq(assets[0].balanceOf(RECIPIENT), need + extra);
            assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 0);
            assertTrue(vm.revertToStateAndDelete(snap));
        }
    }

    function testExactMinimum() external {
        _atBoundary(13_970_000, 13_920_000, 81882352941176470589);
    }

    function testExactMaximum() external {
        _atBoundary(14e6, 13_950_000, 82058823529411764706);
    }

    function testExcessRevertedWithAtomicFailure() external {
        _atBoundary(14_000_001, 13_950_000, 82058823529411764706);
    }

    function testDifferentRangesCommitDifferentAddresses() external {
        PublicOrderSpecV2 memory s = order(2, 1, 1);
        uint128 arrived = 13_969_999;
        Port standard = activate(s, arrived);
        assertEq(standard.activePrincipal(), arrived - 50_000);
        s.minDepositTotal = 13_970_000;
        address custom = fund(s, arrived);
        assertEq(lens.getPortStatus(s).nextRequiredOuts.length, 0);
        vm.expectRevert(Underfunded.selector);
        factory.activate(s);
        deposit(custom, 1);
        assertEq(factory.activate(s), custom);
        assertEq(Port(custom).activePrincipal(), 13_920_000);
        s.minDepositTotal = s.maxDepositTotal;
        address exact = fund(s, 13_974_210);
        vm.expectRevert(Underfunded.selector);
        factory.activate(s);
        assertNotEq(address(standard), custom);
        assertNotEq(address(standard), exact);
        assertNotEq(custom, exact);
        s.minDepositTotal = 13_720_000;
        assertEq(activate(s, 13_720_000).activePrincipal(), 13_670_000);
    }

    function testLaterDepositsAndSurplusBudget() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(10, 2, 1);
        s.feeBudgetTotal = 150_000;
        Port port = activate(s, 14_000_001);
        assertEq(usdg.balanceOf(RETURN_TO), 1);
        assertEq(port.activePrincipal(), 13_850_000);
        deposit(address(port), 2e6);
        assertEq(lens.getPortStatus(s).nextRequiredOuts[0], 6_925_000);
        assertEq(execute(port)[0], 6_925_000);
        deposit(address(port), 3e6);
        assertEq(lens.getPortStatus(s).nextRequiredOuts[0], 6_925_000);
        vm.warp(port.nextDueAt());
        assertEq(execute(port)[0], 6_925_000);
        assertEq(usdg.balanceOf(RETURN_TO), 5_050_001);
        assertEq(usdg.balanceOf(KEEPER), 100_000);
        assertEq(usdg.balanceOf(address(port)), 0);
        assertEq(port.activePrincipal(), 13_850_000);
    }

    function testFixedLadderBranches() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(13, 3, 1);
        s.minDepositTotal = 297_150_000;
        s.maxDepositTotal = 300_150_000;
        s.stepDownBps = 500;
        s.intervalSec = 0;
        s.legs[0].maxPriceX36 = 120e24;
        address p = fund(s, 299_600_000);
        uint256 snap = vm.snapshotState();
        vm.warp(s.deadline);
        vm.prank(KEEPER);
        factory.refund(s);
        assertStatus(Port(p), Port.Status.REFUNDED, 0);
        assertEq(usdg.balanceOf(KEEPER), 50_000);
        assertEq(usdg.balanceOf(RETURN_TO), 299_550_000);
        assertEq(usdg.balanceOf(p), 0);
        assertTrue(vm.revertToStateAndDelete(snap));
        Port port = Port(factory.activate(s));
        assertEq(port.activePrincipal(), 299_450_000);
        uint256[3] memory quantities = [uint256(831805550000000000), 875584789473684211, 924228407407407408];
        for (uint8 i; i < 3; ++i) {
            assertEq(lens.getPortStatus(s).nextRequiredOuts[0], quantities[i]);
            uint256 beforeBalance = usdg.balanceOf(p);
            market.quote(targetPool(s.legs[0]), quantities[i] - 1);
            vm.expectRevert(BelowFloor.selector);
            execute(port);
            assertEq(usdg.balanceOf(p), beforeBalance);
            assertStatus(port, Port.Status.ACTIVE, i);
            market.quote(targetPool(s.legs[0]), quantities[i]);
            assertEq(execute(port)[0], quantities[i]);
            assertEq(market.inputs(i + 1), i == 2 ? 99_816_668 : 99_816_666);
            if (i == 0) {
                snap = vm.snapshotState();
                vm.prank(KEEPER);
                port.cancel(SECRET);
                assertStatus(port, Port.Status.CANCELLED, 1);
                assertEq(port.activePrincipal(), 299_450_000);
                assertEq(usdg.balanceOf(address(market)), 99_816_666);
                assertEq(usdg.balanceOf(KEEPER), 100_000);
                assertEq(usdg.balanceOf(RETURN_TO), 199_683_334);
                assertEq(usdg.balanceOf(p), 0);
                assertTrue(vm.revertToStateAndDelete(snap));
            }
        }
        assertStatus(port, Port.Status.COMPLETED, 3);
        assertEq(usdg.balanceOf(address(market)), 299_450_000);
        assertEq(usdg.balanceOf(KEEPER), 150_000);
        assertEq(usdg.balanceOf(RETURN_TO), 0);
        assertEq(usdg.balanceOf(p), 0);
    }

    function testFiveSliceAmounts() external {
        factory.setToken(address(latch));
        _five(false, 25_250_000, 10_000_000, 15_100_000);
        _five(false, 25_200_000, 9_980_000, 15_070_000);
        _five(true, 25_250_000, 10_000_000, 15_100_000);
    }

    function _five(bool exact, uint128 amount, uint256 bought, uint256 returned) private {
        PublicOrderSpecV2 memory s = order(14, 5, 1);
        s.maxDepositTotal = 25_250_000;
        s.minDepositTotal = exact ? 25_250_000 : 25e6;
        uint256 snap = vm.snapshotState();
        Port port = activate(s, amount);
        execute(port);
        vm.warp(port.nextDueAt());
        execute(port);
        vm.prank(KEEPER);
        factory.cancel(s, SECRET);
        assertStatus(port, Port.Status.CANCELLED, 2);
        assertEq(usdg.balanceOf(address(market)), bought);
        assertEq(usdg.balanceOf(KEEPER), 150_000);
        assertEq(usdg.balanceOf(RETURN_TO), returned);
        assertEq(usdg.balanceOf(address(port)), 0);
        assertTrue(vm.revertToStateAndDelete(snap));
    }
}
