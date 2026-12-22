// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture, PublicOrderSpecV2, Port, TestAsset, PoolKey} from "./LocalFixture.sol";
import {BelowFloor} from "../src/Port.sol";

contract SwapTest is LocalFixture {
    function testFullWidthTwentyFourStepBasketWithoutFees() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(314, 24, 10);
        s.intervalSec = 0;
        s.stepDownBps = 434;
        s.feeBudgetTotal = s.execFeePerSlice = s.cancelOrRefundFee = 0;
        s.minDepositTotal = s.maxDepositTotal = type(uint128).max;
        for (uint256 j; j < 10; ++j) {
            s.legs[j].maxPriceX36 = type(uint256).max;
        }
        Port port = activate(s, type(uint128).max);
        uint256 total = type(uint128).max;
        uint256 spent;
        for (uint256 i; i < 24; ++i) {
            uint256 slice = i == 23 ? total - spent : total / 24;
            uint256[] memory minimum = lens.getPortStatus(s).nextRequiredOuts;
            uint256[] memory out = execute(port);
            assertEq(out.length, 10);
            uint256 consumed;
            for (uint256 j; j < 10; ++j) {
                assertEq(minimum[j], 1);
                assertEq(out[j], j == 9 ? slice - consumed : slice / 10);
                consumed += out[j];
            }
            assertEq(consumed, slice);
            spent += slice;
            assertEq(usdg.balanceOf(address(port)), total - spent);
            assertEq(port.done(), i + 1);
        }
        assertStatus(port, Port.Status.COMPLETED, 24);
        assertEq(usdg.balanceOf(address(market)), total);
        assertEq(usdg.balanceOf(KEEPER), 0);
        assertEq(usdg.balanceOf(RETURN_TO), 0);
        assertEq(market.unlocks(), 24);
        assertEq(market.swaps(), 360);
    }

    function testTenMixedLegsWithRemaindersAndUnits() external {
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(123, 1, 10);
        s.legs[0].weightBps = 999;
        s.legs[9].weightBps = 1001;
        uint256[10] memory amounts;
        uint256[10] memory net;
        uint256 total = 13_924_210;
        uint256 remaining = total;
        for (uint256 i; i < 10; ++i) {
            uint256 input = i == 9 ? remaining : (total * s.legs[i].weightBps) / 10_000;
            remaining -= input;
            amounts[i] = input;
            // A whole output token costs 2 USDG, with 6, 8, or 18 output decimals.
            uint256 scale = i % 3 == 0 ? 1 : i % 3 == 1 ? 100 : 1e12;
            s.legs[i].maxPriceX36 = 2e36 / scale;
            net[i] = (input * scale + 1) / 2;
            market.quote(targetPool(s.legs[i]), net[i]);
        }
        assertEq(remaining, 0);
        address p = fund(s, 13_974_210);
        uint256[] memory preview = lens.getPortStatus(s).nextRequiredOuts;
        for (uint256 i; i < 10; ++i) {
            assertEq(preview[i], net[i]);
        }
        market.quote(targetPool(s.legs[9]), net[9] - 1);
        vm.expectRevert(BelowFloor.selector);
        vm.prank(KEEPER);
        executor.activateAndBurst(s);
        assertEq(p.code.length, 0);
        assertEq(market.swaps(), 0);
        assertEq(usdg.balanceOf(address(market)), 0);
        assertEq(usdg.balanceOf(address(executor)), 0);
        for (uint256 i; i < 10; ++i) {
            assertEq(assets[i].balanceOf(RECIPIENT), 0);
        }
        market.quote(targetPool(s.legs[9]), net[9]);
        factory.activate(s);
        uint256[] memory bought = execute(Port(p));
        assertEq(market.unlocks(), 1);
        assertEq(market.swaps(), 15);
        assertEq(usdg.balanceOf(KEEPER), 50_000);
        assertEq(usdg.balanceOf(address(market)), total);
        assertEq(usdg.balanceOf(p), 0);
        uint256 index;
        for (uint256 i; i < 10; ++i) {
            if (i % 2 == 1) {
                ++index;
                assertEq(
                    market.pools(index), keccak256(abi.encode(PoolKey(address(0), address(usdg), 100, 1, address(0))))
                );
                assertEq(market.inputs(index), amounts[i]);
            }
            ++index;
            assertEq(market.pools(index), keccak256(abi.encode(targetPool(s.legs[i]))));
            assertEq(market.inputs(index), amounts[i]);
            assertEq(bought[i], net[i]);
            assertEq(assets[i].balanceOf(RECIPIENT), net[i]);
        }
    }

    function testRejectPartialOrNonpositiveAtAnyHop() external {
        factory.setToken(address(latch));
        Port p = activate(order(1, 1, 2), 14e6);
        for (uint256 hop = 1; hop <= 3; ++hop) {
            market.injectFault(hop, 0, 0, 0);
            vm.expectRevert(BelowFloor.selector);
            execute(p);
            market.injectFault(0, hop, 0, 0);
            vm.expectRevert(BelowFloor.selector);
            execute(p);
            market.injectFault(0, 0, hop, 0);
            vm.expectRevert(bytes("swap"));
            execute(p);
            market.injectFault(0, 0, 0, hop);
            vm.expectRevert(BelowFloor.selector);
            execute(p);
            assertStatus(p, Port.Status.ACTIVE, 0);
            assertEq(p.lastBurstAt(), 0);
            assertEq(usdg.balanceOf(address(p)), 14e6);
            assertEq(usdg.balanceOf(KEEPER), 0);
            assertEq(assets[0].balanceOf(RECIPIENT), 0);
            assertEq(assets[1].balanceOf(RECIPIENT), 0);
        }
        market.injectFault(0, 0, 0, 0);
        market.quote(PoolKey(address(0), address(usdg), 100, 1, address(0)), 1e18);
        assertEq(execute(p)[1], 1e18);
        assertEq(market.inputs(3), 1e18);
    }

    function testNetTransferAndNegativeDelta() external {
        PublicOrderSpecV2 memory s = order(2, 1, 1);
        Port p = activate(s, 14e6);
        assets[0].mint(RECIPIENT, 1);
        assets[0].configure(TestAsset.Behavior.BurnRecipient, 0);
        vm.expectRevert(BelowFloor.selector);
        execute(p);
        assets[0].configure(TestAsset.Behavior.Standard, 1000);
        vm.expectRevert(BelowFloor.selector);
        execute(p);
        assertEq(assets[0].balanceOf(RECIPIENT), 1);
        market.quote(targetPool(s.legs[0]), 15_500_000);
        assertEq(execute(p)[0], 13_950_000);
        assertEq(assets[0].balanceOf(RECIPIENT), 13_950_001);
        assertEq(usdg.balanceOf(KEEPER), 50_000);
    }

    function testInputTransferOrSettlementFailure() external {
        Port p = activate(order(3, 1, 1), 14e6);
        usdg.configure(TestAsset.Behavior.False, 0);
        vm.expectRevert();
        execute(p);
        usdg.configure(TestAsset.Behavior.Revert, 0);
        vm.expectRevert("transfer");
        execute(p);
        usdg.configure(TestAsset.Behavior.Standard, 100);
        vm.expectRevert(BelowFloor.selector);
        execute(p);
        assertEq(usdg.balanceOf(address(p)), 14e6);
        assertEq(assets[0].balanceOf(RECIPIENT), 0);
        assertEq(market.swaps(), 0);
        usdg.configure(TestAsset.Behavior.NoReturn, 0);
        execute(p);
        assertEq(assets[0].balanceOf(RECIPIENT), 13_950_000);
        assertStatus(p, Port.Status.COMPLETED, 1);
    }
}
