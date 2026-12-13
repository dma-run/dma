// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture} from "./LocalFixture.sol";
import {Port} from "../src/Port.sol";
import {
    Leg, PublicOrderSpec, InvalidSpec, ZeroMinOut, BudgetTooSmall, DuplicateLegToken
} from "../src/PortSpecLib.sol";

contract OrderSpecTest is LocalFixture {
    function test_ValidationOrderAndMalformedFirstFields() public {
        PublicOrderSpec memory spec = order(1, 0, 0);
        spec.recipient = address(0);
        spec.refundTo = address(0);
        spec.inputToken = address(0);
        spec.cancelHash = bytes32(0);
        spec.principalTotal = 0;
        spec.feeBudgetTotal = 0;
        _invalid(spec, InvalidSpec.selector);
        spec.recipient = RECIPIENT;
        _invalid(spec, InvalidSpec.selector);
        spec.refundTo = RETURN_TO;
        _invalid(spec, InvalidSpec.selector);
        spec.inputToken = address(usdc);
        _invalid(spec, InvalidSpec.selector);
        spec.cancelHash = keccak256(abi.encodePacked(SECRET));
        _invalid(spec, InvalidSpec.selector);
        spec.slices = 1;
        spec.legs = order(1, 1, 2).legs;
        _invalid(spec, InvalidSpec.selector);
        spec.principalTotal = 25e6;
        spec.legs[0].minOutPerSlice = 0;
        spec.legs[0].weightBps = 0;
        _invalid(spec, BudgetTooSmall.selector);
        spec.feeBudgetTotal = 50_000;
        _invalid(spec, ZeroMinOut.selector);
        spec.legs[0].minOutPerSlice = 1;
        spec.legs[1].minOutPerSlice = 0;
        _invalid(spec, InvalidSpec.selector);
        spec.legs[0].weightBps = 4999;
        _invalid(spec, ZeroMinOut.selector);
        spec.legs[1].minOutPerSlice = 1;
        spec.legs[1].token = spec.legs[0].token;
        _invalid(spec, DuplicateLegToken.selector);
        spec.legs[1].token = address(assets[1]);
        _invalid(spec, InvalidSpec.selector);
        spec.legs[0].weightBps++;
        validator.validate(spec, address(usdc));

        spec.legs[0].token = address(0);
        _invalid(spec, InvalidSpec.selector);
        spec.legs[0].token = address(usdc);
        _invalid(spec, InvalidSpec.selector);
        spec.legs[0].token = address(assets[0]);
        spec.legs[0].tickSpacing1 = 0;
        _invalid(spec, InvalidSpec.selector);
        spec.legs[0].tickSpacing1 = 1;
        spec.legs[0].tickSpacing2 = -1;
        _invalid(spec, InvalidSpec.selector);
    }

    function test_ValidationBoundsWithoutArithmeticPanics() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        spec.intervalSec = 0;
        validator.validate(spec, address(usdc));
        spec.slices = 2;
        spec.intervalSec = 59;
        _invalid(spec, InvalidSpec.selector);
        spec.intervalSec = 60;
        validator.validate(spec, address(usdc));
        spec.feeBudgetTotal = 1_200_000;
        spec.slices = 24;
        validator.validate(spec, address(usdc));
        spec.slices = 25;
        _invalid(spec, InvalidSpec.selector);
        spec.slices = 0;
        _invalid(spec, InvalidSpec.selector);

        spec = order(2, 1, 0);
        _invalid(spec, InvalidSpec.selector);
        spec = order(2, 1, 10);
        validator.validate(spec, address(usdc));
        spec = order(2, 1, 11);
        _invalid(spec, InvalidSpec.selector);

        spec = order(3, 2, 2);
        spec.principalTotal = 1;
        _invalid(spec, InvalidSpec.selector);
        spec.principalTotal = 3;
        _invalid(spec, InvalidSpec.selector);
        spec.principalTotal = 4;
        validator.validate(spec, address(usdc));
        spec.legs[1].weightBps++;
        _invalid(spec, InvalidSpec.selector);
        spec.legs[1].weightBps -= 2;
        _invalid(spec, InvalidSpec.selector);
        spec.feeBudgetTotal = 99_999;
        _invalid(spec, BudgetTooSmall.selector);
        spec.legs[1].weightBps++;
        spec.feeBudgetTotal++;
        validator.validate(spec, address(usdc));
    }

    function test_LargeWeightsAreInvalidAndUsdcRemainsRecoverable() public {
        PublicOrderSpec memory spec = order(1, 1, 2);
        spec.legs[0].weightBps = 65_535;
        spec.legs[1].weightBps = 1;
        _invalid(spec, InvalidSpec.selector);
        fund(spec, 25_250_000);
        factory.sweep(spec, address(usdc));
        assertEq(usdc.balanceOf(RETURN_TO), 25_250_000);
    }

    function testFuzz_ValidityMatchesCheckedValidator(
        uint8 slices, uint8 count, uint128 principal, uint128 budget, uint128 execution, uint128 settlement, uint256 seed
    ) public {
        PublicOrderSpec memory spec = order(uint64(seed), slices, bound(count, 0, 12));
        spec.principalTotal = principal;
        spec.feeBudgetTotal = budget;
        spec.execFeePerSlice = execution;
        spec.cancelOrRefundFee = settlement;
        spec.intervalSec = uint32(seed);
        for (uint256 i; i < spec.legs.length; ++i) {
            spec.legs[i].weightBps = uint16(uint256(keccak256(abi.encode(seed, i))));
        }
        bool valid = validator.valid(spec, address(usdc));
        (bool success,) = address(validator).staticcall(abi.encodeCall(validator.validate, (spec, address(usdc))));
        assertEq(valid, success);
    }

    function testFuzz_BudgetBoundMatchesValidatorAndProtectsUnspentPrincipal(
        uint8 sliceSeed, uint128 execution, uint128 closing, uint128 supplied
    ) public {
        uint8 slices = uint8(bound(sliceSeed, 1, 24));
        PublicOrderSpec memory spec = order(1, slices, 1);
        spec.execFeePerSlice = execution;
        spec.cancelOrRefundFee = closing;
        spec.feeBudgetTotal = supplied;
        uint256 complete = uint256(slices) * execution;
        uint256 interrupted = (uint256(slices) - 1) * execution + closing;
        bool valid = validator.valid(spec, address(usdc));
        assertEq(valid, supplied >= complete && supplied >= interrupted);
        uint256 minimum = complete > interrupted ? complete : interrupted;
        if (minimum <= type(uint128).max) {
            spec.feeBudgetTotal = uint128(minimum);
            assertTrue(validator.valid(spec, address(usdc)));
            for (uint256 k; k < slices; ++k) {
                uint256 priorFees = k * execution;
                assertLe(priorFees + closing, minimum);
                assertGe(uint256(spec.principalTotal) + minimum - priorFees - closing, spec.principalTotal);
            }
        }
    }

    function testFuzz_ActualLegInputsAndSettlementAccounting(
        uint128 raw, uint8 sliceSeed, uint8 legSeed, uint8 exitSeed, uint128 added, uint256 seed
    ) public {
        enableLatch();
        uint8 slices = uint8(bound(sliceSeed, 1, 24));
        uint256 count = bound(legSeed, 1, 10);
        PublicOrderSpec memory spec = order(uint64(seed), slices, count);
        spec.principalTotal = uint128(bound(raw, 10_000 * uint256(slices), 1e22));
        spec.feeBudgetTotal = uint128(slices) * spec.execFeePerSlice + 4;
        uint16 remaining = 10_000;
        for (uint256 i; i + 1 < count; ++i) {
            uint16 weight = uint16(bound(uint256(keccak256(abi.encode(seed, i))), 1, remaining - (count - i - 1)));
            spec.legs[i].weightBps = weight;
            remaining -= weight;
        }
        spec.legs[count - 1].weightBps = remaining;
        uint256 iterations = bound(exitSeed, 0, slices);
        Port port = activate(spec);
        usdc.mint(address(port), added);
        uint256 invested;
        uint256[] memory expected = new uint256[](iterations * count);
        for (uint256 i; i < iterations; ++i) {
            uint256 base = spec.principalTotal / slices;
            uint256 amount = i + 1 == slices ? spec.principalTotal - base * i : base;
            uint256 assigned;
            for (uint256 j; j < count; ++j) {
                uint256 input = j + 1 == count ? amount - assigned : amount * spec.legs[j].weightBps / 10_000;
                expected[i * count + j] = input;
                assigned += input;
            }
            assertEq(assigned, amount);
            invested += amount;
            execute(port);
            vm.warp(block.timestamp + spec.intervalSec);
        }
        for (uint256 i; i < expected.length; ++i) assertEq(market.inputs(i), expected[i]);
        assertEq(market.inputCount(), expected.length);
        if (iterations < slices) {
            vm.prank(KEEPER);
            port.cancel(SECRET);
        } else {
            assertEq(invested, spec.principalTotal);
        }
        uint256 fees = iterations * spec.execFeePerSlice + (iterations < slices ? spec.cancelOrRefundFee : 0);
        assertEq(usdc.balanceOf(address(market)), invested);
        assertEq(usdc.balanceOf(KEEPER), fees);
        assertEq(usdc.balanceOf(RETURN_TO), uint256(spec.principalTotal) + spec.feeBudgetTotal + added - invested - fees);
        assertEq(usdc.balanceOf(address(port)), 0);
    }

    function testFuzz_Create2MatchesForArbitraryOrder(uint64 nonce, uint128 amount, uint8 index) public {
        PublicOrderSpec memory spec = order(nonce, 1, bound(index, 1, 10));
        if (spec.legs.length > 1) enableLatch();
        spec.principalTotal = uint128(bound(amount, 10_000, type(uint128).max));
        (address predicted, bytes32 salt) = factory.predictPort(spec);
        assertEq(predicted, validator.predict(address(factory), factory.portImpl(), salt));
        assertEq(address(activate(spec)), predicted);
        spec.nonce ^= uint64(1) << uint64(index % 64);
        assertNotEq(predict(spec), predicted);
    }

    function _invalid(PublicOrderSpec memory spec, bytes4 error) private {
        vm.expectRevert(error);
        validator.validate(spec, address(usdc));
        assertFalse(validator.valid(spec, address(usdc)));
    }
}
