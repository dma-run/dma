// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortSpecLib, PublicOrderSpecV2, InvalidSpec} from "./PortSpecLib.sol";
import {Port, Ended} from "./Port.sol";
import {IERC20} from "./TokenTransfer.sol";
import {CallGuard} from "./CallGuard.sol";

error UnauthorizedSetter();
error TokenAlreadySet();
error InvalidToken();
error LatchMissing();
error Underfunded();

contract PortFactory is CallGuard {
    address public immutable usdg;
    address public immutable poolManager;
    address public immutable portImpl;
    uint256 public immutable latchThreshold;
    address public token;
    address public tokenSetter;

    event TokenSet(address indexed token);
    event PortActivated(
        address indexed port,
        bytes32 indexed salt,
        PublicOrderSpecV2 spec,
        uint128 activePrincipal,
        uint256 excessRefunded
    );

    constructor(address usdg_, address poolManager_, address dmaToken_, uint256 latchThreshold_) {
        if (block.chainid != PortSpecLib.CHAIN_ID || latchThreshold_ == 0) revert InvalidSpec();
        if (usdg_.code.length == 0 || poolManager_.code.length == 0 || poolManager_ == usdg_) revert InvalidToken();
        usdg = usdg_;
        poolManager = poolManager_;
        portImpl = address(new Port(address(this), usdg_, poolManager_));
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
        if (token_ == address(0) || token_ == usdg || token_.code.length == 0) revert InvalidToken();
        token = token_;
        tokenSetter = address(0);
        emit TokenSet(token_);
    }

    function predictPort(PublicOrderSpecV2 calldata spec) public view returns (address port, bytes32 salt) {
        salt = PortSpecLib.salt(spec);
        port = PortSpecLib.computePort(address(this), portImpl, salt);
    }

    function activate(PublicOrderSpecV2 calldata spec) external nonReentrant returns (address port) {
        PortSpecLib.validateSpec(spec, usdg);
        if (block.timestamp >= spec.deadline) revert Ended();
        bytes32 salt;
        (port, salt) = predictPort(spec);
        bool deployed = port.code.length != 0;
        if (deployed && Port(port).status() != Port.Status.IDLE) revert Ended();

        uint256 balance = IERC20(usdg).balanceOf(port);
        if (balance < spec.minDepositTotal) revert Underfunded();
        if (PortSpecLib.latchRequired(spec)) {
            address latchToken = token;
            if (latchToken == address(0) || IERC20(latchToken).balanceOf(spec.recipient) < latchThreshold) {
                revert LatchMissing();
            }
        }
        if (!deployed) port = _clone(salt);
        uint128 principal = PortSpecLib.principal(spec, balance);
        uint256 excess = balance - principal - spec.feeBudgetTotal;
        Port(port).initializeActive(salt, spec, principal, excess);
        emit PortActivated(port, salt, spec, principal, excess);
    }

    function cancel(PublicOrderSpecV2 calldata spec, bytes32 secret) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).cancelFromFactory(secret, msg.sender);
    }

    function refund(PublicOrderSpecV2 calldata spec) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).refundFromFactory(msg.sender);
    }

    function sweep(PublicOrderSpecV2 calldata spec, address asset) external nonReentrant returns (address port) {
        port = _settlementPort(spec);
        Port(port).sweepFromFactory(asset, msg.sender);
    }

    function _settlementPort(PublicOrderSpecV2 calldata spec) private returns (address port) {
        if (!PortSpecLib.recoverable(spec, usdg)) revert InvalidSpec();
        bytes32 salt;
        (port, salt) = predictPort(spec);
        if (port.code.length != 0) return port;
        port = _clone(salt);
        Port(port).initializeIdle(salt, spec, PortSpecLib.isValidSpec(spec, usdg));
    }

    function _clone(bytes32 salt) private returns (address port) {
        bytes memory init = PortSpecLib.cloneInit(portImpl);
        assembly ("memory-safe") {
            port := create2(0, add(init, 32), mload(init), salt)
            if iszero(port) { revert(0, 0) }
        }
    }
}
