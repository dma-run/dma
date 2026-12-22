// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Test, Vm} from "forge-std/Test.sol";
import {LocalFixture, PublicOrderSpecV2, LegV2, Port, PortFactory, PortLens, TestAsset} from "./LocalFixture.sol";
import {PortSpecLib} from "../src/PortSpecLib.sol";

contract EncodingTest is Test {
    address private constant USDG = 0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168;

    function testSolidityVectors() external {
        vm.chainId(4663);
        vm.etch(USDG, address(new TestAsset()).code);
        PortFactory factory = new PortFactory(USDG, address(this), address(0), 1);
        string memory json = vm.readFile("test/fixtures/orders.json");
        address fixedImpl = vm.parseJsonAddress(json, ".implementation");
        assertEq(keccak256(PortSpecLib.cloneInit(fixedImpl)), vm.parseJsonBytes32(json, ".initHash"));
        for (uint256 i; i < 4; ++i) {
            string memory item = string.concat(".vectors[", vm.toString(i), "]");
            PublicOrderSpecV2 memory s = _readSpec(json, string.concat(item, ".spec"));
            bytes memory encoded = abi.encode(s);
            assertEq(encoded, vm.parseJsonBytes(json, string.concat(item, ".encoded")));
            assertEq(encoded.length, 32 * (19 + 9 * s.legs.length));
            (address p, bytes32 salt) = factory.predictPort(s);
            assertEq(salt, keccak256(encoded));
            assertEq(salt, vm.parseJsonBytes32(json, string.concat(item, ".salt")));
            assertEq(
                PortSpecLib.computePort(vm.parseJsonAddress(json, ".factory"), fixedImpl, salt),
                vm.parseJsonAddress(json, string.concat(item, ".port"))
            );
            assertTrue(new PortLens(address(factory)).getPortStatus(s).specValid);
            assertEq(factory.sweep(s, address(0)), p);
            assertEq(p.code.length, 45);
            assertEq(p.code, PortSpecLib.cloneRuntime(factory.portImpl()));
            assertEq(Port(p).salt(), salt);
            assertEq(abi.encode(Port(p).getSpec()), encoded);
            (address again, bytes32 afterSalt) = factory.predictPort(s);
            assertEq(again, p);
            assertEq(afterSalt, salt);
            emit log_named_bytes("clone", abi.encode(address(factory), factory.portImpl(), salt, p, p.code));
        }
    }

    function _readSpec(string memory json, string memory path) private view returns (PublicOrderSpecV2 memory s) {
        s.version = uint8(vm.parseJsonUint(json, string.concat(path, ".version")));
        s.chainId = uint64(vm.parseJsonUint(json, string.concat(path, ".chainId")));
        s.recipient = vm.parseJsonAddress(json, string.concat(path, ".recipient"));
        s.refundTo = vm.parseJsonAddress(json, string.concat(path, ".refundTo"));
        s.inputToken = vm.parseJsonAddress(json, string.concat(path, ".inputToken"));
        s.minDepositTotal = uint128(vm.parseJsonUint(json, string.concat(path, ".minDepositTotal")));
        s.maxDepositTotal = uint128(vm.parseJsonUint(json, string.concat(path, ".maxDepositTotal")));
        s.feeBudgetTotal = uint128(vm.parseJsonUint(json, string.concat(path, ".feeBudgetTotal")));
        s.execFeePerSlice = uint128(vm.parseJsonUint(json, string.concat(path, ".execFeePerSlice")));
        s.cancelOrRefundFee = uint128(vm.parseJsonUint(json, string.concat(path, ".cancelOrRefundFee")));
        s.slices = uint8(vm.parseJsonUint(json, string.concat(path, ".slices")));
        s.stepDownBps = uint16(vm.parseJsonUint(json, string.concat(path, ".stepDownBps")));
        s.intervalSec = uint32(vm.parseJsonUint(json, string.concat(path, ".intervalSec")));
        s.deadline = uint64(vm.parseJsonUint(json, string.concat(path, ".deadline")));
        s.cancelHash = vm.parseJsonBytes32(json, string.concat(path, ".cancelHash"));
        s.nonce = uint64(vm.parseJsonUint(json, string.concat(path, ".nonce")));
        uint256 count;
        while (vm.keyExistsJson(json, string.concat(path, ".legs[", vm.toString(count), "].token"))) ++count;
        s.legs = new LegV2[](count);
        for (uint256 j; j < count; ++j) {
            string memory leg = string.concat(path, ".legs[", vm.toString(j), "]");
            s.legs[j] = LegV2(
                vm.parseJsonAddress(json, string.concat(leg, ".token")),
                uint16(vm.parseJsonUint(json, string.concat(leg, ".weightBps"))),
                vm.parseJsonUint(json, string.concat(leg, ".maxPriceX36")),
                uint24(vm.parseJsonUint(json, string.concat(leg, ".fee1"))),
                int24(vm.parseJsonInt(json, string.concat(leg, ".tickSpacing1"))),
                vm.parseJsonAddress(json, string.concat(leg, ".hooks1")),
                uint24(vm.parseJsonUint(json, string.concat(leg, ".fee2"))),
                int24(vm.parseJsonInt(json, string.concat(leg, ".tickSpacing2"))),
                vm.parseJsonAddress(json, string.concat(leg, ".hooks2"))
            );
        }
    }
}

contract EventTest is LocalFixture {
    function testConsumerLogs() external {
        emit log_named_bytes(
            "actors",
            abi.encode(
                address(factory),
                address(registry),
                address(latch),
                address(usdg),
                RECIPIENT,
                RETURN_TO,
                KEEPER,
                address(executor)
            )
        );
        PublicOrderSpecV2 memory s = order(123, 2, 1);
        address p = fund(s, 14_000_001);
        vm.recordLogs();
        factory.setToken(address(latch));
        registry.announce(s);
        vm.prank(KEEPER);
        executor.activateAndBurst(s);
        vm.prank(KEEPER);
        factory.cancel(s, SECRET);
        deposit(p, 100);
        factory.sweep(s, address(usdg));

        s = order(124, 1, 1);
        address q = fund(s, 13_974_210);
        factory.activate(s);
        vm.warp(s.deadline);
        vm.prank(KEEPER);
        Port(q).refund();
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i; i < logs.length; ++i) {
            Vm.Log memory entry = logs[i];
            if (
                entry.emitter == p || entry.emitter == q || entry.emitter == address(factory)
                    || entry.emitter == address(registry)
            ) {
                emit log_named_bytes("event", abi.encode(entry.emitter, entry.topics, entry.data));
            }
        }
    }
}
