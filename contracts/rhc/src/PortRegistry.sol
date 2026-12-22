// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {PortSpecLib, PublicOrderSpecV2} from "./PortSpecLib.sol";
import {PortFactory} from "./PortFactory.sol";

contract PortRegistry {
    address public immutable portFactory;

    event PortAnnounced(address indexed port, bytes32 indexed salt, PublicOrderSpecV2 spec);

    constructor(address portFactory_) {
        portFactory = portFactory_;
    }

    function announce(PublicOrderSpecV2 calldata spec) external returns (address port, bytes32 salt) {
        PortFactory factory = PortFactory(portFactory);
        PortSpecLib.validateSpec(spec, factory.usdg());
        (port, salt) = factory.predictPort(spec);
        emit PortAnnounced(port, salt, spec);
    }
}
