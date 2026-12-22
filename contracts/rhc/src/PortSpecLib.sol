// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

struct LegV2 {
    address token;
    uint16 weightBps;
    uint256 maxPriceX36;
    uint24 fee1;
    int24 tickSpacing1;
    address hooks1;
    uint24 fee2;
    int24 tickSpacing2;
    address hooks2;
}

struct PublicOrderSpecV2 {
    uint8 version;
    uint64 chainId;
    address recipient;
    address refundTo;
    address inputToken;
    uint128 minDepositTotal;
    uint128 maxDepositTotal;
    uint128 feeBudgetTotal;
    uint128 execFeePerSlice;
    uint128 cancelOrRefundFee;
    uint8 slices;
    uint16 stepDownBps;
    uint32 intervalSec;
    uint64 deadline;
    bytes32 cancelHash;
    uint64 nonce;
    LegV2[] legs;
}

error InvalidSpec();
error BudgetTooSmall();
error ZeroPriceCap();
error DuplicateLegToken();

library PortSpecLib {
    uint256 internal constant CHAIN_ID = 4663;
    uint256 internal constant BPS = 10_000;

    function salt(PublicOrderSpecV2 calldata spec) internal pure returns (bytes32) {
        return keccak256(abi.encode(spec));
    }

    function cloneRuntime(address implementation) internal pure returns (bytes memory) {
        return abi.encodePacked(hex"363d3d373d3d3d363d73", implementation, hex"5af43d82803e903d91602b57fd5bf3");
    }

    function cloneInit(address implementation) internal pure returns (bytes memory) {
        return abi.encodePacked(hex"3d602d80600a3d3981f3", cloneRuntime(implementation));
    }

    function computePort(address factory, address implementation, bytes32 orderSalt) internal pure returns (address) {
        bytes32 hash = keccak256(abi.encodePacked(hex"ff", factory, orderSalt, keccak256(cloneInit(implementation))));
        return address(uint160(uint256(hash)));
    }

    function latchRequired(PublicOrderSpecV2 calldata spec) internal pure returns (bool) {
        return spec.slices > 1 || spec.legs.length > 1;
    }

    // Only the order committed to this address may specify a recovery destination.
    function recoverable(PublicOrderSpecV2 calldata spec, address usdg) internal view returns (bool) {
        return spec.version == 2 && spec.chainId == CHAIN_ID && spec.chainId == block.chainid && spec.inputToken == usdg
            && spec.refundTo != address(0);
    }

    function validateSpec(PublicOrderSpecV2 calldata spec, address usdg) internal view {
        bytes4 problem = validationError(spec, usdg);
        if (problem == bytes4(0)) return;
        if (problem == BudgetTooSmall.selector) revert BudgetTooSmall();
        if (problem == ZeroPriceCap.selector) revert ZeroPriceCap();
        if (problem == DuplicateLegToken.selector) revert DuplicateLegToken();
        revert InvalidSpec();
    }

    function isValidSpec(PublicOrderSpecV2 calldata spec, address usdg) internal view returns (bool) {
        return validationError(spec, usdg) == bytes4(0);
    }

    function validationError(PublicOrderSpecV2 calldata spec, address usdg) private view returns (bytes4) {
        if (!recoverable(spec, usdg) || spec.recipient == address(0) || spec.cancelHash == 0) {
            return InvalidSpec.selector;
        }
        uint256 n = spec.slices;
        uint256 m = spec.legs.length;
        if (n == 0 || n > 24 || m == 0 || m > 10) return InvalidSpec.selector;
        uint256 step = spec.stepDownBps;
        if (n == 1 ? step != 0 : step > 2000 || (n - 1) * step >= BPS || (step < 50 && spec.intervalSec < 60)) {
            return InvalidSpec.selector;
        }
        uint256 budget = spec.feeBudgetTotal;
        uint256 execFee = spec.execFeePerSlice;
        if (budget < n * execFee || budget < (n - 1) * execFee + spec.cancelOrRefundFee) {
            return BudgetTooSmall.selector;
        }
        if (spec.minDepositTotal <= budget || spec.minDepositTotal > spec.maxDepositTotal) {
            return InvalidSpec.selector;
        }

        uint256 base = (spec.minDepositTotal - budget) / n;
        uint256 weight;
        uint256 allocated;
        for (uint256 j; j < m; ++j) {
            LegV2 calldata leg = spec.legs[j];
            if (priceCap(leg.maxPriceX36, n - 1, step) == 0) return ZeroPriceCap.selector;
            if (
                leg.token == address(0) || leg.token == usdg || leg.weightBps == 0 || leg.tickSpacing2 <= 0
                    || leg.tickSpacing1 < 0 || (leg.tickSpacing1 == 0 && (leg.fee1 != 0 || leg.hooks1 != address(0)))
            ) {
                return InvalidSpec.selector;
            }
            for (uint256 k; k < j; ++k) {
                if (spec.legs[k].token == leg.token) return DuplicateLegToken.selector;
            }
            weight += leg.weightBps;
            if (j + 1 < m) {
                uint256 input = weightedAmount(base, leg.weightBps);
                if (input == 0) return InvalidSpec.selector;
                allocated += input;
            }
        }
        // The last leg receives the remainder. Check malformed weights before subtracting.
        // Every positive input at a positive integer price requires at least one unit.
        return weight == BPS && allocated < base ? bytes4(0) : InvalidSpec.selector;
    }

    function principal(PublicOrderSpecV2 calldata spec, uint256 balance) internal pure returns (uint128) {
        uint128 funded = balance > spec.maxDepositTotal ? spec.maxDepositTotal : uint128(balance);
        return funded - spec.feeBudgetTotal;
    }

    function slicePrincipal(uint128 total, uint256 slices, uint256 index) internal pure returns (uint256) {
        uint256 base = total / slices;
        return index + 1 == slices ? total - base * index : base;
    }

    function weightedAmount(uint256 slice, uint16 weight) internal pure returns (uint256) {
        return slice * weight / BPS;
    }

    // Split before multiplying. The sum is bounded by the initial cap even at uint256.max.
    function priceCap(uint256 initial, uint256 index, uint256 step) internal pure returns (uint256) {
        uint256 factor = BPS - index * step;
        return (initial / BPS) * factor + (initial % BPS) * factor / BPS;
    }

    function requiredOut(uint256 input, uint256 initial, uint256 index, uint256 step) internal pure returns (uint256) {
        // A validated leg spends 1..uint128.max. The scaled numerator fits in 248 bits.
        return 1 + (input * 1e36 - 1) / priceCap(initial, index, step);
    }

    function requiredOuts(PublicOrderSpecV2 calldata spec, uint128 total, uint8 index)
        internal
        pure
        returns (uint256[] memory outputs)
    {
        uint256 slice = slicePrincipal(total, spec.slices, index);
        uint256 remaining = slice;
        outputs = new uint256[](spec.legs.length);
        for (uint256 j; j < outputs.length; ++j) {
            LegV2 calldata leg = spec.legs[j];
            uint256 amount = j + 1 == outputs.length ? remaining : weightedAmount(slice, leg.weightBps);
            remaining -= amount;
            outputs[j] = requiredOut(amount, leg.maxPriceX36, index, spec.stepDownBps);
        }
    }
}
