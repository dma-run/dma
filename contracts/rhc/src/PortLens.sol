// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortFactory} from "./PortFactory.sol";
import {Port} from "./Port.sol";
import {PortSpecLib, PublicOrderSpecV2} from "./PortSpecLib.sol";
import {IERC20} from "./TokenTransfer.sol";

contract PortLens {
    struct PortSnapshot {
        address port;
        bytes32 salt;
        bool deployed;
        bool isPort;
        Port.Status status;
        uint8 done;
        uint8 slices;
        uint256 usdgBalance;
        uint128 activePrincipal;
        uint128 minDepositTotal;
        uint128 maxDepositTotal;
        uint64 activatedAt;
        uint64 lastBurstAt;
        uint64 nextDueAt;
        uint64 deadline;
        bool specValid;
        bool expired;
        bool latchRequired;
        bool latchSatisfied;
        uint256[] nextRequiredOuts;
    }

    struct PortSummary {
        address port;
        bool deployed;
        bool isPort;
        Port.Status status;
        uint8 done;
        uint8 slices;
        uint256 usdgBalance;
        uint128 activePrincipal;
        uint64 nextDueAt;
        uint64 deadline;
        uint64 lastBurstAt;
        address recipient;
        address refundTo;
    }

    PortFactory public immutable factory;

    constructor(address portFactory_) {
        factory = PortFactory(portFactory_);
    }

    function getFactoryState()
        external
        view
        returns (
            address token,
            address tokenSetter,
            uint256 latchThreshold,
            address portImpl,
            address usdg,
            address poolManager
        )
    {
        return (
            factory.token(),
            factory.tokenSetter(),
            factory.latchThreshold(),
            factory.portImpl(),
            factory.usdg(),
            factory.poolManager()
        );
    }

    function getPortStatus(PublicOrderSpecV2 calldata spec) external view returns (PortSnapshot memory result) {
        (result.port, result.salt) = factory.predictPort(spec);
        address input = factory.usdg();
        result.deployed = result.port.code.length != 0;
        result.isPort = result.deployed
            && result.port.codehash == keccak256(PortSpecLib.cloneRuntime(factory.portImpl()))
            && Port(result.port).salt() == result.salt;
        result.slices = spec.slices;
        result.deadline = spec.deadline;
        result.expired = block.timestamp >= spec.deadline;
        result.usdgBalance = IERC20(input).balanceOf(result.port);
        result.minDepositTotal = spec.minDepositTotal;
        result.maxDepositTotal = spec.maxDepositTotal;
        result.specValid = PortSpecLib.isValidSpec(spec, input);
        result.latchRequired = PortSpecLib.latchRequired(spec);
        if (result.isPort) {
            Port port = Port(result.port);
            result.status = port.status();
            result.done = port.done();
            result.activatedAt = port.activatedAt();
            result.lastBurstAt = port.lastBurstAt();
            result.nextDueAt = port.nextDueAt();
            result.activePrincipal = port.activePrincipal();
        }
        // A latched order never depends on a later token read.
        result.latchSatisfied = !result.latchRequired || result.activePrincipal != 0;
        if (!result.specValid || result.expired || (result.deployed && !result.isPort)) return result;
        if (result.status == Port.Status.IDLE) {
            if (result.latchRequired) {
                address token = factory.token();
                result.latchSatisfied =
                    token != address(0) && IERC20(token).balanceOf(spec.recipient) >= factory.latchThreshold();
            }
            if (result.usdgBalance >= spec.minDepositTotal) {
                result.nextRequiredOuts =
                    PortSpecLib.requiredOuts(spec, PortSpecLib.principal(spec, result.usdgBalance), 0);
            }
        } else if (result.status == Port.Status.ACTIVE && result.nextDueAt < spec.deadline) {
            result.nextRequiredOuts = PortSpecLib.requiredOuts(spec, result.activePrincipal, result.done);
        }
    }

    function getPortsBatch(address[] calldata ports) external view returns (PortSummary[] memory summaries) {
        IERC20 usdg = IERC20(factory.usdg());
        address implementation = factory.portImpl();
        bytes32 runtimeHash = keccak256(PortSpecLib.cloneRuntime(implementation));
        summaries = new PortSummary[](ports.length);
        for (uint256 i; i < ports.length; ++i) {
            address account = ports[i];
            PortSummary memory summary = summaries[i];
            summary.port = account;
            summary.deployed = account.code.length != 0;
            summary.usdgBalance = usdg.balanceOf(account);
            Port port = Port(account);
            summary.isPort = account.codehash == runtimeHash
                && account == PortSpecLib.computePort(address(factory), implementation, port.salt());
            if (summary.isPort) {
                PublicOrderSpecV2 memory spec = port.getSpec();
                summary.status = port.status();
                summary.done = port.done();
                summary.slices = spec.slices;
                summary.activePrincipal = port.activePrincipal();
                summary.nextDueAt = port.nextDueAt();
                summary.deadline = spec.deadline;
                summary.lastBurstAt = port.lastBurstAt();
                summary.recipient = spec.recipient;
                summary.refundTo = spec.refundTo;
            }
        }
    }

    function getAddressProfile(address target)
        external
        view
        returns (
            uint256 codeSize,
            bool isEip7702,
            address delegateTarget,
            uint256 ethBalance,
            uint256 usdgBalance,
            uint256 dmaBalance
        )
    {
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
        ethBalance = target.balance;
        usdgBalance = IERC20(factory.usdg()).balanceOf(target);
        address token = factory.token();
        if (token != address(0)) dmaBalance = IERC20(token).balanceOf(target);
    }
}
