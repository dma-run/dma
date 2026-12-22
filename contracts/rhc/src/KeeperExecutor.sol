// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortFactory} from "./PortFactory.sol";
import {Port} from "./Port.sol";
import {PublicOrderSpecV2} from "./PortSpecLib.sol";
import {TokenTransfer} from "./TokenTransfer.sol";

contract KeeperExecutor {
    address public immutable owner;
    PortFactory public immutable factory;
    address private immutable usdg;

    error NotOwner();

    constructor(address factory_) {
        owner = msg.sender;
        factory = PortFactory(factory_);
        usdg = factory.usdg();
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    function activateAndBurst(PublicOrderSpecV2 calldata spec)
        external
        onlyOwner
        returns (address port, uint256[] memory amountsOut)
    {
        port = factory.activate(spec);
        amountsOut = Port(port).burst();
    }

    function withdraw(address recipient, uint256 amount) external onlyOwner {
        TokenTransfer.send(usdg, recipient, amount);
    }
}
