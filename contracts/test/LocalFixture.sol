// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Test} from "forge-std/Test.sol";
import {PortFactory} from "../src/PortFactory.sol";
import {PortRegistry} from "../src/PortRegistry.sol";
import {PortLens} from "../src/PortLens.sol";
import {Port} from "../src/Port.sol";
import {PublicOrderSpec, Leg, PortSpecLib} from "../src/PortSpecLib.sol";
import {PoolKey} from "../src/interfaces/IPoolManager.sol";
import {TestAsset, LocalMarket} from "./LocalMarket.sol";

contract SpecValidator {
    function validate(PublicOrderSpec calldata spec, address input) external pure {
        PortSpecLib.validateSpec(spec, input);
    }

    function valid(PublicOrderSpec calldata spec, address input) external pure returns (bool) {
        return PortSpecLib.isValidSpec(spec, input);
    }

    function predict(address factory, address impl, bytes32 salt) external pure returns (address) {
        return PortSpecLib.computePort(factory, impl, salt);
    }

    function orderSalt(PublicOrderSpec calldata spec) external pure returns (bytes32) {
        return PortSpecLib.salt(spec);
    }
}

abstract contract LocalFixture is Test {
    TestAsset internal usdc;
    TestAsset internal latch;
    TestAsset[10] internal assets;
    LocalMarket internal market;
    PortFactory internal factory;
    PortRegistry internal registry;
    PortLens internal lens;
    SpecValidator internal validator;
    address internal constant RECIPIENT = address(0x1000);
    address internal constant RETURN_TO = address(0x2000);
    address internal constant KEEPER = address(0x3000);
    bytes32 internal constant SECRET = bytes32(uint256(0xff12));
    uint256 internal constant THRESHOLD = 1_000_000 ether;

    function setUp() public virtual {
        vm.warp(1_796_622_418);
        usdc = new TestAsset();
        latch = new TestAsset();
        market = new LocalMarket();
        factory = new PortFactory(address(usdc), address(market), address(0), THRESHOLD);
        registry = new PortRegistry(address(factory));
        lens = new PortLens(address(factory));
        validator = new SpecValidator();
        for (uint256 i; i < assets.length; ++i) {
            assets[i] = new TestAsset();
            assets[i].mint(address(market), 1e28);
        }
        latch.mint(RECIPIENT, THRESHOLD);
    }

    function order(uint64 nonce, uint8 slices, uint256 count) internal view returns (PublicOrderSpec memory spec) {
        spec = PublicOrderSpec(
            RECIPIENT, RETURN_TO, address(usdc), 25e6, 250_000, 50_000, 50_000, slices, 1200,
            uint64(block.timestamp + 1 days), keccak256(abi.encodePacked(SECRET)), nonce, new Leg[](count)
        );
        uint16 share = count == 0 ? 0 : uint16(10_000 / count);
        for (uint256 i; i < count; ++i) {
            uint16 weight = i + 1 == count ? uint16(10_000 - (count - 1) * share) : share;
            spec.legs[i] = Leg(address(assets[i % assets.length]), weight, 1, 3000, 60, address(0), 3000, 60, address(0));
        }
    }

    function predict(PublicOrderSpec memory spec) internal view returns (address account) {
        (account,) = factory.predictPort(spec);
    }

    function fund(PublicOrderSpec memory spec, uint256 amount) internal returns (address account) {
        account = predict(spec);
        usdc.mint(address(this), amount);
        assertTrue(usdc.transfer(account, amount));
    }

    function activate(PublicOrderSpec memory spec) internal returns (Port port) {
        address account = fund(spec, uint256(spec.principalTotal) + spec.feeBudgetTotal);
        assertEq(factory.activate(spec), account);
        return Port(account);
    }

    function enableLatch() internal {
        factory.setToken(address(latch));
    }

    function execute(Port port) internal returns (uint256[] memory) {
        vm.prank(KEEPER);
        return port.burst();
    }

    function hop(Leg memory leg, bool second) internal view returns (PoolKey memory) {
        if (second) return PoolKey(address(0), leg.token, leg.fee2, leg.tickSpacing2, leg.hooks2);
        return PoolKey(address(0), address(usdc), leg.fee1, leg.tickSpacing1, leg.hooks1);
    }
}
