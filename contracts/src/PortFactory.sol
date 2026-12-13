// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortSpecLib, PublicOrderSpec, InvalidSpec} from "./PortSpecLib.sol";
import {Port, Ended} from "./Port.sol";
import {IERC20} from "./TokenTransfer.sol";
import {CallGuard} from "./CallGuard.sol";

error UnauthorizedSetter();
error TokenAlreadySet();
error InvalidToken();
error LatchMissing();
error Underfunded();

contract PortFactory is CallGuard {
    address public immutable usdc;
    address public immutable poolManager;
    address public immutable portImpl;
    uint256 public immutable latchThreshold;
    address public token;
    address public tokenSetter;

    event TokenSet(address indexed token);
    event PortActivated(address indexed port, bytes32 indexed salt, PublicOrderSpec spec, uint256 excessRefunded);

    constructor(address usdc_, address poolManager_, address dmaToken_, uint256 latchThreshold_) {
        usdc = usdc_;
        poolManager = poolManager_;
        portImpl = address(new Port(address(this), usdc_, poolManager_));
        latchThreshold = latchThreshold_;
        if (dmaToken_ == address(0)) tokenSetter = msg.sender;
        else _setToken(dmaToken_);
    }

    function setToken(address token_) external nonReentrant {
        if (msg.sender != tokenSetter) revert UnauthorizedSetter();
        if (token != address(0)) revert TokenAlreadySet();
        _setToken(token_);
    }

    function _setToken(address token_) private {
        if (token_ == address(0) || token_ == usdc || token_.code.length == 0) revert InvalidToken();
        token = token_;
        tokenSetter = address(0);
        emit TokenSet(token_);
    }

    function predictPort(PublicOrderSpec calldata spec) public view returns (address port, bytes32 salt) {
        salt = PortSpecLib.salt(spec);
        port = PortSpecLib.computePort(address(this), portImpl, salt);
    }

    function activate(PublicOrderSpec calldata spec) external nonReentrant returns (address port) {
        PortSpecLib.validateSpec(spec, usdc);
        if (block.timestamp >= spec.deadline) revert Ended();
        bytes32 salt;
        (port, salt) = predictPort(spec);
        bool deployed = port.code.length != 0;
        if (deployed && Port(port).status() != Port.Status.IDLE) revert Ended();

        if (PortSpecLib.latchRequired(spec)) {
            address latchToken = token;
            if (latchToken == address(0) || IERC20(latchToken).balanceOf(spec.recipient) < latchThreshold) {
                revert LatchMissing();
            }
        }
        if (IERC20(usdc).balanceOf(port) < PortSpecLib.requiredTotal(spec)) revert Underfunded();
        if (!deployed) port = _clone(salt);
        uint256 excess = Port(port).initializeActive(salt, spec);
        emit PortActivated(port, salt, spec, excess);
    }

    function cancel(PublicOrderSpec calldata spec, bytes32 secret) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).cancelFromFactory(secret, msg.sender);
    }

    function refund(PublicOrderSpec calldata spec) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).refundFromFactory(msg.sender);
    }

    function sweep(PublicOrderSpec calldata spec, address sweepToken) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).sweepFromFactory(sweepToken);
    }

    function _settlementPort(PublicOrderSpec calldata spec) private returns (address port) {
        bytes32 salt;
        (port, salt) = predictPort(spec);
        if (port.code.length != 0) return port;
        if (spec.refundTo == address(0) || spec.inputToken != usdc) revert InvalidSpec();

        port = _clone(salt);
        Port(port).initializeIdle(
            salt,
            spec.refundTo,
            PortSpecLib.requiredTotal(spec),
            spec.deadline,
            spec.cancelHash,
            spec.feeBudgetTotal,
            spec.cancelOrRefundFee,
            PortSpecLib.isValidSpec(spec, usdc)
        );
    }

    function _clone(bytes32 salt) private returns (address port) {
        bytes memory init = PortSpecLib.cloneInit(portImpl);
        assembly ("memory-safe") {
            port := create2(0, add(init, 32), mload(init), salt)
            if iszero(port) { revert(0, 0) }
        }
    }
}
