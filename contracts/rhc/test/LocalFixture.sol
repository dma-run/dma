// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Test} from "forge-std/Test.sol";
import {PortFactory} from "../src/PortFactory.sol";
import {PortRegistry} from "../src/PortRegistry.sol";
import {PortLens} from "../src/PortLens.sol";
import {KeeperExecutor} from "../src/KeeperExecutor.sol";
import {Port} from "../src/Port.sol";
import {PublicOrderSpecV2, LegV2, PortSpecLib} from "../src/PortSpecLib.sol";
import {PoolKey} from "../src/interfaces/IPoolManager.sol";
import {TestAsset, LocalMarket} from "./LocalMarket.sol";

abstract contract LocalFixture is Test {
    TestAsset internal usdg;
    TestAsset internal latch;
    TestAsset[10] internal assets;
    LocalMarket internal market;
    PortFactory internal factory;
    PortRegistry internal registry;
    PortLens internal lens;
    KeeperExecutor internal executor;
    address internal constant RECIPIENT = address(0x1000);
    address internal constant RETURN_TO = address(0x2000);
    address internal constant KEEPER = address(0x3000);
    address internal constant PAYER = address(0x4000);
    address internal constant OTHER = address(0x5000);
    bytes32 internal constant SECRET = keccak256("synthetic cancellation test");
    uint256 internal constant THRESHOLD = 500_000 ether;

    function setUp() public virtual {
        vm.chainId(4663);
        vm.warp(1_797_245_224);
        usdg = new TestAsset();
        latch = new TestAsset();
        market = new LocalMarket();
        factory = new PortFactory(address(usdg), address(market), address(0), THRESHOLD);
        registry = new PortRegistry(address(factory));
        lens = new PortLens(address(factory));
        vm.prank(KEEPER);
        executor = new KeeperExecutor(address(factory));
        for (uint256 i; i < assets.length; ++i) {
            assets[i] = new TestAsset();
            assets[i].mint(address(market), type(uint192).max);
        }
        latch.mint(RECIPIENT, THRESHOLD);
    }

    function order(uint64 nonce, uint8 slices, uint256 count) internal view returns (PublicOrderSpecV2 memory spec) {
        spec = PublicOrderSpecV2(
            2,
            4663,
            RECIPIENT,
            RETURN_TO,
            address(usdg),
            13_860_000,
            14e6,
            uint128(slices) * 50_000,
            50_000,
            50_000,
            slices,
            0,
            60,
            uint64(block.timestamp + 1 days),
            keccak256(abi.encodePacked(SECRET)),
            nonce,
            new LegV2[](count)
        );
        uint16 share = count == 0 ? 0 : uint16(10_000 / count);
        for (uint256 i; i < count; ++i) {
            uint16 weight = i + 1 == count ? uint16(10_000 - (count - 1) * share) : share;
            bool viaEth = i % 2 == 1;
            spec.legs[i] = LegV2(
                address(assets[i % assets.length]),
                weight,
                1e36,
                viaEth ? 100 : 0,
                viaEth ? int24(1) : int24(0),
                address(0),
                0,
                200,
                address(0xbadc0de)
            );
        }
    }

    function predict(PublicOrderSpecV2 memory spec) internal view returns (address account) {
        (account,) = factory.predictPort(spec);
    }

    function deposit(address account, uint256 amount) internal {
        usdg.mint(PAYER, amount);
        vm.prank(PAYER);
        assertTrue(usdg.transfer(account, amount));
    }

    function fund(PublicOrderSpecV2 memory spec, uint256 amount) internal returns (address account) {
        account = predict(spec);
        deposit(account, amount);
    }

    function activate(PublicOrderSpecV2 memory spec, uint256 amount) internal returns (Port port) {
        address account = fund(spec, amount);
        assertEq(factory.activate(spec), account);
        return Port(account);
    }

    function execute(Port port) internal returns (uint256[] memory) {
        vm.prank(KEEPER);
        return port.burst();
    }

    function targetPool(LegV2 memory leg) internal view returns (PoolKey memory) {
        address input = leg.tickSpacing1 == 0 ? address(usdg) : address(0);
        bool z = input < leg.token;
        return PoolKey(z ? input : leg.token, z ? leg.token : input, leg.fee2, leg.tickSpacing2, leg.hooks2);
    }

    function assertStatus(Port port, Port.Status expected, uint8 count) internal view {
        assertEq(uint8(port.status()), uint8(expected));
        assertEq(port.done(), count);
    }
}
