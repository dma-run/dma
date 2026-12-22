// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture, PublicOrderSpecV2, Port, PortLens} from "./LocalFixture.sol";
import {PortSpecLib, InvalidSpec, ZeroPriceCap, DuplicateLegToken, BudgetTooSmall} from "../src/PortSpecLib.sol";
import {Underfunded} from "../src/PortFactory.sol";

contract SpecTest is LocalFixture {
    function _invalid(PublicOrderSpecV2 memory s, bytes4 reason) internal {
        vm.expectRevert(reason);
        registry.announce(s);
        vm.expectRevert(reason);
        factory.activate(s);
        PortLens.PortSnapshot memory status = lens.getPortStatus(s);
        assertFalse(status.specValid);
        assertEq(status.nextRequiredOuts.length, 0);
        assertEq(status.port, predict(s));
    }

    function _valid(PublicOrderSpecV2 memory s) internal {
        (address p, bytes32 salt) = registry.announce(s);
        assertEq(p, predict(s));
        assertEq(salt, keccak256(abi.encode(s)));
        assertTrue(lens.getPortStatus(s).specValid);
        vm.expectRevert(Underfunded.selector);
        factory.activate(s);
    }

    function testIdentityAndLengths() external {
        PublicOrderSpecV2 memory s = order(0, 1, 1);
        bytes32 original = keccak256(abi.encode(s));
        s.version = 1;
        assertNotEq(keccak256(abi.encode(s)), original);
        _invalid(s, InvalidSpec.selector);
        s.version = 2;
        s.chainId = 99901;
        assertNotEq(keccak256(abi.encode(s)), original);
        _invalid(s, InvalidSpec.selector);
        vm.chainId(99901);
        _invalid(s, InvalidSpec.selector);
        s.chainId = 4663;
        _invalid(s, InvalidSpec.selector);
        vm.chainId(4663);
        s.recipient = address(0);
        _invalid(s, InvalidSpec.selector);
        s.recipient = RECIPIENT;
        s.refundTo = address(0);
        _invalid(s, InvalidSpec.selector);
        s.refundTo = RETURN_TO;
        s.inputToken = address(latch);
        _invalid(s, InvalidSpec.selector);
        s.inputToken = address(usdg);
        s.cancelHash = 0;
        _invalid(s, InvalidSpec.selector);
        _invalid(order(0, 0, 1), InvalidSpec.selector);
        _invalid(order(0, 1, 0), InvalidSpec.selector);
        _invalid(order(0, 25, 1), InvalidSpec.selector);
        _invalid(order(0, 1, 11), InvalidSpec.selector);
        _valid(order(0, 24, 10));
    }

    function testLadderAndIntegerBounds() external {
        PublicOrderSpecV2 memory s = order(1, 1, 1);
        s.stepDownBps = 1;
        _invalid(s, InvalidSpec.selector);
        s = order(1, 2, 1);
        s.stepDownBps = 49;
        s.intervalSec = 59;
        _invalid(s, InvalidSpec.selector);
        s.intervalSec = 60;
        _valid(s);
        s.stepDownBps = 50;
        s.intervalSec = 0;
        _valid(s);
        s.intervalSec = 1;
        _valid(s);
        s.legs[0].maxPriceX36 = 1;
        _invalid(s, ZeroPriceCap.selector);
        s.legs[0].maxPriceX36 = 0;
        _invalid(s, ZeroPriceCap.selector);
        s.legs[0].maxPriceX36 = type(uint256).max;
        s.stepDownBps = 2000;
        _valid(s);
        s.stepDownBps = 2001;
        _invalid(s, InvalidSpec.selector);
        s = order(1, 24, 1);
        s.stepDownBps = 434;
        _valid(s);
        s.stepDownBps = 435;
        _invalid(s, InvalidSpec.selector);
        s = order(1, 6, 1);
        s.stepDownBps = 2000;
        _invalid(s, InvalidSpec.selector);
    }

    function testBudgetRangeAndSkew() external {
        PublicOrderSpecV2 memory s = order(1, 2, 2);
        s.minDepositTotal = s.feeBudgetTotal;
        _invalid(s, InvalidSpec.selector);
        s.minDepositTotal = s.maxDepositTotal + 1;
        _invalid(s, InvalidSpec.selector);
        s.minDepositTotal = s.feeBudgetTotal + 3;
        _invalid(s, InvalidSpec.selector);
        s.minDepositTotal++;
        _valid(s);
        s.legs[0].weightBps = 1;
        s.legs[1].weightBps = 9999;
        _invalid(s, InvalidSpec.selector);
        s.legs[0].weightBps = 9999;
        s.legs[1].weightBps = 1;
        _valid(s);
        s.cancelOrRefundFee++;
        _invalid(s, BudgetTooSmall.selector);
        s.cancelOrRefundFee = 1;
        s.feeBudgetTotal--;
        _invalid(s, BudgetTooSmall.selector);
        s.execFeePerSlice = type(uint128).max;
        s.feeBudgetTotal = type(uint128).max;
        _invalid(s, BudgetTooSmall.selector);
        s = order(99, 1, 1);
        s.execFeePerSlice = 0;
        s.cancelOrRefundFee = 0;
        s.feeBudgetTotal = 0;
        s.minDepositTotal = 1;
        s.maxDepositTotal = type(uint128).max;
        _valid(s);
        s.legs[0].maxPriceX36 = 1;
        Port p = activate(s, type(uint256).max);
        assertEq(p.activePrincipal(), type(uint128).max);
        assertEq(usdg.balanceOf(RETURN_TO), type(uint256).max - type(uint128).max);
        assertEq(lens.getPortStatus(s).nextRequiredOuts[0], uint256(type(uint128).max) * 1e36);
        p.cancel(SECRET);
        assertEq(usdg.balanceOf(RETURN_TO), type(uint256).max);
    }

    function testLegRules() external {
        PublicOrderSpecV2 memory s = order(9, 1, 2);
        _valid(s);
        s.legs[0].token = s.legs[1].token;
        _invalid(s, DuplicateLegToken.selector);
        s.legs[0].token = address(usdg);
        _invalid(s, InvalidSpec.selector);
        s.legs[0].token = address(0);
        _invalid(s, InvalidSpec.selector);
        s = order(9, 1, 2);
        s.legs[0].tickSpacing1 = -1;
        _invalid(s, InvalidSpec.selector);
        s.legs[0].tickSpacing1 = 0;
        s.legs[0].fee1 = 1;
        _invalid(s, InvalidSpec.selector);
        s.legs[0].fee1 = 0;
        s.legs[0].hooks1 = OTHER;
        _invalid(s, InvalidSpec.selector);
        s.legs[0].tickSpacing1 = 1;
        _valid(s);
        s.legs[1].tickSpacing2 = 0;
        _invalid(s, InvalidSpec.selector);
        s.legs[1].tickSpacing2 = -1;
        _invalid(s, InvalidSpec.selector);
        s = order(9, 1, 2);
        s.legs[1].weightBps = 0;
        _invalid(s, InvalidSpec.selector);
        s.legs[1].weightBps = 4999;
        _invalid(s, InvalidSpec.selector);
        s.legs[0].weightBps = type(uint16).max;
        _invalid(s, InvalidSpec.selector);
    }

    function testAddressAndBatch() external {
        PublicOrderSpecV2 memory s = order(42, 1, 1);
        address[] memory batch = new address[](7);
        (batch[0],) = registry.announce(s);
        (address again,) = registry.announce(s);
        assertEq(again, batch[0]);
        assertEq(batch[0].code.length, 0);
        batch[1] = address(latch);
        batch[2] = factory.sweep(order(43, 1, 1), address(0));
        s.nonce = 44;
        Port p = activate(s, 14e6);
        batch[3] = address(p);
        batch[4] = factory.cancel(order(45, 1, 1), SECRET);
        batch[5] = OTHER;
        vm.etch(OTHER, address(p).code);
        batch[6] = batch[3];
        PortLens.PortSummary[] memory results = lens.getPortsBatch(batch);
        assertEq(results.length, batch.length);
        for (uint256 i; i < batch.length; ++i) {
            assertEq(results[i].port, batch[i]);
            assertEq(results[i].deployed, i != 0);
            assertEq(results[i].isPort, i >= 2 && i != 5);
            assertEq(results[i].usdgBalance, usdg.balanceOf(batch[i]));
        }
        assertEq(results[2].recipient, RECIPIENT);
        assertEq(results[2].refundTo, RETURN_TO);
        assertEq(results[2].slices, 1);
        assertEq(uint8(results[2].status), uint8(Port.Status.IDLE));
        assertEq(results[3].activePrincipal, 13_950_000);
        assertEq(results[3].nextDueAt, p.activatedAt());
        assertEq(uint8(results[4].status), uint8(Port.Status.CANCELLED));
        assertEq(lens.getPortsBatch(new address[](0)).length, 0);
        assertEq(address(lens.factory()), address(factory));
        (address token, address setter, uint256 threshold, address impl, address input, address manager) =
            lens.getFactoryState();
        assertEq(token, address(0));
        assertEq(setter, address(this));
        assertEq(threshold, THRESHOLD);
        assertEq(impl, factory.portImpl());
        assertEq(input, address(usdg));
        assertEq(manager, address(market));
    }

    function testDelegationProfile() external {
        vm.etch(RECIPIENT, abi.encodePacked(hex"ef0100", OTHER));
        vm.deal(RECIPIENT, 123);
        usdg.mint(RECIPIENT, 345);
        factory.setToken(address(latch));
        (uint256 size, bool delegated, address target, uint256 ethAmount, uint256 amount, uint256 dma) =
            lens.getAddressProfile(RECIPIENT);
        assertEq(size, 23);
        assertTrue(delegated);
        assertEq(target, OTHER);
        assertEq(ethAmount, 123);
        assertEq(amount, 345);
        assertEq(dma, THRESHOLD);
        vm.etch(RECIPIENT, abi.encodePacked(hex"ab0100", OTHER));
        (, delegated, target,,,) = lens.getAddressProfile(RECIPIENT);
        assertFalse(delegated);
        assertEq(target, address(0));
    }
}
