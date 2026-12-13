// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortFactory} from "contracts/src/PortFactory.sol";
import {Port} from "contracts/src/Port.sol";
import {PublicOrderSpec} from "contracts/src/PortSpecLib.sol";
import {TokenTransfer} from "contracts/src/TokenTransfer.sol";

contract KeeperExecutor {
    address public immutable owner;
    PortFactory public immutable factory;
    address private immutable usdc;

    error NotOwner();

    constructor(address factory_) {
        owner = msg.sender;
        factory = PortFactory(factory_);
        usdc = factory.usdc();
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    function activateAndBurst(PublicOrderSpec calldata spec)
        external onlyOwner returns (address port, uint256[] memory amountsOut)
    {
        port = factory.activate(spec);
        amountsOut = Port(port).burst();
    }

    function withdraw(address recipient, uint256 amount) external onlyOwner {
        TokenTransfer.send(usdc, recipient, amount);
    }
}
