// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Math} from "openzeppelin/utils/math/Math.sol";
import {LocalFixture, PublicOrderSpecV2, Port, PortLens} from "./LocalFixture.sol";
import {PortSpecLib, InvalidSpec, ZeroPriceCap, BudgetTooSmall} from "../src/PortSpecLib.sol";
import {Underfunded} from "../src/PortFactory.sol";

contract ArithmeticFuzzTest is LocalFixture {
    function testFuzzRounding(uint128 amount, uint256 cap, uint8 count, uint16 step) external pure {
        uint256 i = uint256(count) % 24;
        uint256 bps = uint256(step) % 2001;
        if (i > 0) bps %= 1 + 9999 / i;
        if (amount == 0) amount = 1;
        uint256 target = Math.mulDiv(cap, 10_000 - i * bps, 10_000);
        assertEq(PortSpecLib.priceCap(cap, i, bps), target);
        if (target == 0) return;
        uint256 need = PortSpecLib.requiredOut(amount, cap, i, bps);
        assertEq(need, Math.mulDiv(amount, 1e36, target, Math.Rounding.Ceil));
        uint256 scaled = uint256(amount) * 1e36;
        assertLt((need - 1) * target, scaled);
        // If need is greater than one then target is smaller than scaled.
        assertGe(need * target, scaled);
    }

    function testFuzzValidSlicesAndLegs(uint128 principal, uint256 initial, uint8 count, uint8 width, uint16 step)
        external
    {
        uint8 n = count % 24 + 1;
        uint8 m = width % 10 + 1;
        PublicOrderSpecV2 memory s = order(123, n, m);
        s.stepDownBps = n == 1 ? 0 : uint16(uint256(step) % (1 + Math.min(2000, 9999 / (n - 1))));
        s.minDepositTotal = s.feeBudgetTotal + uint128(n) * 100;
        s.maxDepositTotal = type(uint128).max;
        if (initial < 10_000) initial += 10_000;
        for (uint256 j; j < m; ++j) {
            s.legs[j].maxPriceX36 = initial - j;
        }
        principal = uint128(bound(principal, uint256(n) * 100, type(uint128).max - s.feeBudgetTotal));
        uint256 balance = uint256(principal) + s.feeBudgetTotal;
        address p = fund(s, balance);
        PortLens.PortSnapshot memory preview = lens.getPortStatus(s);
        assertTrue(preview.specValid);
        assertEq(preview.activePrincipal, 0);
        _verifyFirst(s, preview.nextRequiredOuts, principal);
        factory.setToken(address(latch));
        assertEq(factory.activate(s), p);
        assertEq(Port(p).activePrincipal(), principal);
        assertEq(lens.getPortStatus(s).nextRequiredOuts, preview.nextRequiredOuts);
    }

    function _verifyFirst(PublicOrderSpecV2 memory s, uint256[] memory required, uint128 principal) private pure {
        uint256 slice = uint256(principal) / s.slices;
        uint256 spent;
        for (uint256 j; j < s.legs.length; ++j) {
            uint256 input = j + 1 == s.legs.length ? slice - spent : Math.mulDiv(slice, s.legs[j].weightBps, 10_000);
            assertGt(input, 0);
            spent += input;
            assertEq(required[j], Math.mulDiv(input, 1e36, s.legs[j].maxPriceX36, Math.Rounding.Ceil));
        }
        assertEq(spent, slice);
    }

    function testFuzzBudgetAndRange(uint64 e, uint64 c, uint64 spare, uint8 count, uint8 mode) external {
        uint8 n = count % 24 + 1;
        PublicOrderSpecV2 memory s = order(1, n, 1);
        uint256 minimum = uint256(n - 1) * e + Math.max(e, c);
        s.execFeePerSlice = e;
        s.cancelOrRefundFee = c;
        s.feeBudgetTotal = uint128(minimum) + spare;
        s.minDepositTotal = s.feeBudgetTotal + uint128(n);
        s.maxDepositTotal = s.minDepositTotal + 1_000_000;
        if (minimum > 0) {
            uint128 original = s.feeBudgetTotal;
            s.feeBudgetTotal = uint128(minimum - 1);
            vm.expectRevert(BudgetTooSmall.selector);
            factory.activate(s);
            assertFalse(lens.getPortStatus(s).specValid);
            s.feeBudgetTotal = original;
        }
        factory.setToken(address(latch));
        uint256 amount = mode % 4 == 3 ? s.maxDepositTotal + 1 : s.minDepositTotal + uint256(mode % 4) - 1;
        address p = fund(s, amount);
        if (amount < s.minDepositTotal) {
            vm.expectRevert(Underfunded.selector);
            factory.activate(s);
            assertEq(p.code.length, 0);
            deposit(p, 1);
            ++amount;
        }
        factory.activate(s);
        uint256 principal = Math.min(amount, s.maxDepositTotal) - s.feeBudgetTotal;
        assertEq(Port(p).activePrincipal(), principal);
        uint256 steps = mode % (n + 1);
        for (uint256 i; i < steps; ++i) {
            vm.warp(Port(p).nextDueAt());
            execute(Port(p));
        }
        if (steps < n) {
            vm.prank(KEEPER);
            Port(p).cancel(SECRET);
        }
        uint256 spent = steps == n ? principal : steps * (principal / n);
        uint256 paid = steps * e + (steps == n ? 0 : c);
        assertLe(paid, s.feeBudgetTotal);
        assertEq(usdg.balanceOf(address(market)), spent);
        assertEq(usdg.balanceOf(KEEPER), paid);
        assertEq(usdg.balanceOf(RETURN_TO), amount - spent - paid);
        assertEq(usdg.balanceOf(p), 0);
    }

    function testFuzzInvalid(uint64 nonce, uint8 selector, uint16 weight) external {
        PublicOrderSpecV2 memory s = order(nonce, 2, 2);
        bytes4 problem = InvalidSpec.selector;
        uint256 choice = selector % 7;
        if (choice == 0) s.chainId = uint64(4664) + selector;
        if (choice == 1) s.stepDownBps = 2001 + uint16(selector);
        if (choice == 2) s.legs[0].weightBps = weight == 5000 ? 5001 : weight;
        if (choice == 3) s.legs[1].tickSpacing2 = -1 - int24(uint24(weight));
        if (choice == 4) {
            s.stepDownBps = 50;
            s.legs[0].maxPriceX36 = selector % 2;
            problem = ZeroPriceCap.selector;
        }
        if (choice == 5) s.minDepositTotal = weight;
        if (choice == 6) s.legs[0].fee1 = uint24(weight) + 1;
        assertFalse(lens.getPortStatus(s).specValid);
        vm.expectRevert(problem);
        registry.announce(s);
        vm.expectRevert(problem);
        factory.activate(s);
    }
}
