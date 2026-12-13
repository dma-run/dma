// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture} from "./LocalFixture.sol";
import {Port, Ended, NotDue} from "../src/Port.sol";
import {PortLens} from "../src/PortLens.sol";
import {PublicOrderSpec} from "../src/PortSpecLib.sol";

contract DueTimeTest is LocalFixture {
    uint64 internal constant MAX = type(uint64).max;

    function start(uint8 slices, uint32 interval, uint64 time)
        private returns (PublicOrderSpec memory spec, Port port)
    {
        spec = order(1, slices, 1);
        spec.deadline = MAX;
        spec.intervalSec = interval;
        enableLatch();
        vm.warp(time);
        port = activate(spec);
        assertEq(port.nextDueAt(), time);
        execute(port);
    }

    function test_LastSecondFirstBurstCapsViewAndRefundsAtDeadline() public {
        (PublicOrderSpec memory spec, Port port) = start(2, 60, MAX - 1);
        assertEq(port.nextDueAt(), MAX);
        vm.expectRevert(NotDue.selector);
        port.burst();
        vm.warp(MAX);
        vm.expectRevert(Ended.selector);
        port.burst();
        port.refund();
        assertEq(uint8(port.status()), uint8(Port.Status.REFUNDED));
        assertEq(usdc.balanceOf(RETURN_TO), uint256(spec.principalTotal) / 2 + 150_000);
    }

    function test_ExactTopValueThenCappedViewIncludingLens() public {
        PublicOrderSpec memory ordinary = order(2, 1, 1);
        Port normalPort = activate(ordinary);
        (PublicOrderSpec memory spec, Port port) = start(3, 60, MAX - 61);
        assertEq(port.nextDueAt(), MAX - 1);
        vm.warp(MAX - 2);
        vm.expectRevert(NotDue.selector);
        port.burst();
        vm.warp(MAX - 1);
        execute(port);
        assertEq(port.done(), 2);
        assertEq(port.nextDueAt(), MAX);
        assertEq(lens.getPortStatus(spec).nextDueAt, MAX);
        address[] memory accounts = new address[](2);
        accounts[0] = address(normalPort);
        accounts[1] = address(port);
        PortLens.PortSummary[] memory summaries = lens.getPortsBatch(accounts);
        assertEq(summaries[0].nextDueAt, normalPort.nextDueAt());
        assertEq(summaries[1].nextDueAt, MAX);
    }

    function testFuzz_WideDueComparisonAndCappedView(uint32 intervalSeed, uint64 back, uint64 probeSeed) public {
        uint32 interval = uint32(bound(intervalSeed, 60, type(uint32).max));
        uint256 first = uint256(MAX) - bound(back, 1, uint256(interval) * 2);
        (, Port port) = start(3, interval, uint64(first));
        uint256 sum = first + interval;
        uint256 limit = sum < MAX ? sum : MAX;
        assertEq(port.nextDueAt(), limit);
        vm.warp(bound(probeSeed, first, limit - 1));
        vm.expectRevert(NotDue.selector);
        port.burst();
        if (sum < MAX) {
            vm.warp(sum);
            execute(port);
            assertEq(port.done(), 2);
        }
    }

    function test_ObservedClockUsesExactScheduledTime() public {
        uint64 time = 1_796_622_418;
        (, Port port) = start(2, 1200, time);
        assertEq(port.nextDueAt(), time + 1200);
        vm.warp(time + 1199);
        vm.expectRevert(NotDue.selector);
        port.burst();
        vm.warp(time + 1200);
        execute(port);
        assertEq(port.nextDueAt(), 0);
    }
}
