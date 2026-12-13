// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortFactory} from "./PortFactory.sol";
import {Port} from "./Port.sol";
import {PortSpecLib, PublicOrderSpec} from "./PortSpecLib.sol";
import {IERC20} from "./TokenTransfer.sol";

contract PortLens {
    struct PortSnapshot {
        address port;
        bytes32 salt;
        bool deployed;
        bool isPort;
        Port.Status status;
        uint8 state;
        uint8 done;
        uint8 slices;
        uint256 usdcBalance;
        uint256 requiredTotal;
        uint64 activatedAt;
        uint64 lastBurstAt;
        uint64 nextDueAt;
        uint64 deadline;
        bool specValid;
        bool latchRequired;
        bool latchSatisfied;
    }

    struct PortSummary {
        address port;
        bool isPort;
        Port.Status status;
        uint8 done;
        uint8 slices;
        uint256 usdcBalance;
        uint64 nextDueAt;
        uint64 deadline;
        uint64 lastBurstAt;
        address recipient;
        address refundTo;
    }

    PortFactory private immutable factory;

    constructor(address portFactory_) {
        factory = PortFactory(portFactory_);
    }

    function getFactoryState() external view returns (
        address token, address tokenSetter, uint256 latchThreshold, address portImpl, address usdc, address poolManager
    ) {
        return (
            factory.token(), factory.tokenSetter(), factory.latchThreshold(),
            factory.portImpl(), factory.usdc(), factory.poolManager()
        );
    }

    function getPortStatus(PublicOrderSpec calldata spec) external view returns (PortSnapshot memory result) {
        (result.port, result.salt) = factory.predictPort(spec);
        address input = factory.usdc();
        result.deployed = result.port.code.length != 0;
        result.isPort = result.deployed && result.port.codehash == keccak256(PortSpecLib.cloneRuntime(factory.portImpl()));
        result.slices = spec.slices;
        result.deadline = spec.deadline;
        result.usdcBalance = IERC20(input).balanceOf(result.port);
        result.requiredTotal = PortSpecLib.requiredTotal(spec);
        result.specValid = PortSpecLib.isValidSpec(spec, input);
        result.latchRequired = PortSpecLib.latchRequired(spec);
        address token = result.latchRequired ? factory.token() : address(0);
        result.latchSatisfied = !result.latchRequired
            || (token != address(0) && IERC20(token).balanceOf(spec.recipient) >= factory.latchThreshold());

        if (result.isPort) {
            Port port = Port(result.port);
            result.status = port.status();
            result.done = port.done();
            result.activatedAt = port.activatedAt();
            result.lastBurstAt = port.lastBurstAt();
            result.nextDueAt = port.nextDueAt();
        }
        if (result.status == Port.Status.IDLE) {
            result.state = result.specValid && result.usdcBalance >= result.requiredTotal ? 1 : 0;
        } else {
            result.state = uint8(result.status) + 1;
        }
    }

    function getPortsBatch(address[] calldata ports) external view returns (PortSummary[] memory summaries) {
        IERC20 usdc = IERC20(factory.usdc());
        bytes32 runtimeHash = keccak256(PortSpecLib.cloneRuntime(factory.portImpl()));
        summaries = new PortSummary[](ports.length);
        for (uint256 i; i < ports.length; ++i) {
            address account = ports[i];
            PortSummary memory summary = summaries[i];
            summary.port = account;
            summary.usdcBalance = usdc.balanceOf(account);
            summary.isPort = account.codehash == runtimeHash;
            if (summary.isPort) {
                Port port = Port(account);
                PublicOrderSpec memory spec = port.getSpec();
                summary.status = port.status();
                summary.done = port.done();
                summary.slices = spec.slices;
                summary.nextDueAt = port.nextDueAt();
                summary.deadline = spec.deadline;
                summary.lastBurstAt = port.lastBurstAt();
                summary.recipient = spec.recipient;
                summary.refundTo = spec.refundTo;
            }
        }
    }

    function getAddressProfile(address target) external view returns (
        uint256 codeSize, bool isEip7702, address delegateTarget,
        uint256 hypeBalance, uint256 usdcBalance, uint256 dmaBalance
    ) {
        codeSize = target.code.length;
        if (codeSize == 23) {
            bytes memory code = target.code;
            bytes32 designation;
            assembly ("memory-safe") {
                designation := mload(add(code, 32))
            }
            if (bytes3(designation) == hex"ef0100") {
                isEip7702 = true;
                delegateTarget = address(bytes20(designation << 24));
            }
        }
        hypeBalance = target.balance;
        usdcBalance = IERC20(factory.usdc()).balanceOf(target);
        address token = factory.token();
        if (token != address(0)) dmaBalance = IERC20(token).balanceOf(target);
    }
}
