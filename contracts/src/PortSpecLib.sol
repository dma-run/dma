// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

struct Leg {
    address token;
    uint16 weightBps;
    uint128 minOutPerSlice;
    uint24 fee1;
    int24 tickSpacing1;
    address hooks1;
    uint24 fee2;
    int24 tickSpacing2;
    address hooks2;
}

struct PublicOrderSpec {
    address recipient;
    address refundTo;
    address inputToken;
    uint128 principalTotal;
    uint128 feeBudgetTotal;
    uint128 execFeePerSlice;
    uint128 cancelOrRefundFee;
    uint8 slices;
    uint32 intervalSec;
    uint64 deadline;
    bytes32 cancelHash;
    uint64 nonce;
    Leg[] legs;
}

error InvalidSpec();
error BudgetTooSmall();
error ZeroMinOut();
error DuplicateLegToken();

library PortSpecLib {
    uint256 internal constant MAX_SLICES = 24;
    uint256 internal constant MAX_LEGS = 10;
    uint256 internal constant MIN_INTERVAL_SEC = 60;
    uint256 internal constant BPS = 10_000;

    function salt(PublicOrderSpec calldata spec) internal pure returns (bytes32) {
        return keccak256(abi.encode(spec));
    }

    function requiredTotal(PublicOrderSpec calldata spec) internal pure returns (uint256) {
        return uint256(spec.principalTotal) + spec.feeBudgetTotal;
    }

    function latchRequired(PublicOrderSpec calldata spec) internal pure returns (bool) {
        return spec.slices > 1 || spec.legs.length > 1;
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

    function validateSpec(PublicOrderSpec calldata spec, address usdc) internal pure {
        bytes4 problem = validationError(spec, usdc);
        if (problem == InvalidSpec.selector) revert InvalidSpec();
        if (problem == BudgetTooSmall.selector) revert BudgetTooSmall();
        if (problem == ZeroMinOut.selector) revert ZeroMinOut();
        if (problem == DuplicateLegToken.selector) revert DuplicateLegToken();
    }

    function isValidSpec(PublicOrderSpec calldata spec, address usdc) internal pure returns (bool) {
        return validationError(spec, usdc) == bytes4(0);
    }

    function slicePrincipal(uint256 principal, uint256 slices, uint256 index) internal pure returns (uint256) {
        uint256 base = principal / slices;
        return index == slices - 1 ? principal - base * index : base;
    }

    function weightedAmount(uint256 slice, uint256 weight) internal pure returns (uint256) {
        return slice * weight / BPS;
    }

    function validationError(PublicOrderSpec calldata spec, address usdc) private pure returns (bytes4) {
        if (spec.recipient == address(0) || spec.refundTo == address(0) || spec.inputToken != usdc || spec.cancelHash == 0) {
            return InvalidSpec.selector;
        }

        uint256 slices = spec.slices;
        uint256 length = spec.legs.length;
        if (slices == 0 || slices > MAX_SLICES || length == 0 || length > MAX_LEGS) return InvalidSpec.selector;
        if (slices > 1 && spec.intervalSec < MIN_INTERVAL_SEC) return InvalidSpec.selector;
        uint256 base = spec.principalTotal / slices;
        if (base == 0) return InvalidSpec.selector;

        uint256 executionFee = spec.execFeePerSlice;
        uint256 budget = spec.feeBudgetTotal;
        if (budget < slices * executionFee || budget < (slices - 1) * executionFee + spec.cancelOrRefundFee) {
            return BudgetTooSmall.selector;
        }

        uint256 weight;
        for (uint256 j; j < length; ++j) {
            Leg calldata leg = spec.legs[j];
            if (leg.minOutPerSlice == 0) return ZeroMinOut.selector;
            if (leg.token == address(0) || leg.token == usdc || leg.weightBps == 0 || leg.tickSpacing1 <= 0 || leg.tickSpacing2 <= 0) {
                return InvalidSpec.selector;
            }
            weight += leg.weightBps;
        }
        for (uint256 a; a < length; ++a) {
            for (uint256 b = a + 1; b < length; ++b) {
                if (spec.legs[a].token == spec.legs[b].token) return DuplicateLegToken.selector;
            }
        }
        if (weight != BPS) return InvalidSpec.selector;

        uint256 remaining = base;
        for (uint256 j; j + 1 < length; ++j) {
            uint256 amount = weightedAmount(base, spec.legs[j].weightBps);
            if (amount == 0) return InvalidSpec.selector;
            remaining -= amount;
        }
        return remaining == 0 ? InvalidSpec.selector : bytes4(0);
    }
}
