// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture} from "./LocalFixture.sol";
import {Port} from "../src/Port.sol";
import {PortSpecLib, Leg, PublicOrderSpec} from "../src/PortSpecLib.sol";

contract SpecVectorsTest is LocalFixture {
    function test_EncodingSaltInitCodeAndPortVectors() public view {
        string memory json = vm.readFile("test/fixtures/spec_vectors.json");
        assertEq(keccak256(abi.encodePacked(vm.parseJsonBytes32(json, ".cancelSecret"))),
                 vm.parseJsonBytes32(json, ".cancelHash"));
        for (uint256 i; i < 5; ++i) _assertVector(json, string.concat(".vectors[", vm.toString(i), "]"));
    }

    function _assertVector(string memory json, string memory item) private view {
        PublicOrderSpec memory spec = _readSpec(json, string.concat(item, ".spec"));
        bytes memory encoded = abi.encode(spec);
        assertEq(encoded, vm.parseJsonBytes(json, string.concat(item, ".encoded")));
        if (spec.legs.length == 1) assertEq(encoded.length, 768);
        bytes32 salt = validator.orderSalt(spec);
        assertEq(salt, keccak256(encoded));
        assertEq(salt, vm.parseJsonBytes32(json, string.concat(item, ".salt")));
        address impl = vm.parseJsonAddress(json, string.concat(item, ".implementation"));
        assertEq(keccak256(PortSpecLib.cloneInit(impl)), vm.parseJsonBytes32(json, string.concat(item, ".initHash")));
        assertEq(PortSpecLib.computePort(vm.parseJsonAddress(json, string.concat(item, ".factory")), impl, salt),
                 vm.parseJsonAddress(json, string.concat(item, ".port")));
    }

    function _readSpec(string memory json, string memory item) private view returns (PublicOrderSpec memory spec) {
        spec.recipient = vm.parseJsonAddress(json, string.concat(item, ".recipient"));
        spec.refundTo = vm.parseJsonAddress(json, string.concat(item, ".refundTo"));
        spec.inputToken = vm.parseJsonAddress(json, string.concat(item, ".inputToken"));
        spec.principalTotal = uint128(vm.parseJsonUint(json, string.concat(item, ".principalTotal")));
        spec.feeBudgetTotal = uint128(vm.parseJsonUint(json, string.concat(item, ".feeBudgetTotal")));
        spec.execFeePerSlice = uint128(vm.parseJsonUint(json, string.concat(item, ".execFeePerSlice")));
        spec.cancelOrRefundFee = uint128(vm.parseJsonUint(json, string.concat(item, ".cancelOrRefundFee")));
        spec.slices = uint8(vm.parseJsonUint(json, string.concat(item, ".slices")));
        spec.intervalSec = uint32(vm.parseJsonUint(json, string.concat(item, ".intervalSec")));
        spec.deadline = uint64(vm.parseJsonUint(json, string.concat(item, ".deadline")));
        spec.cancelHash = vm.parseJsonBytes32(json, string.concat(item, ".cancelHash"));
        spec.nonce = uint64(vm.parseJsonUint(json, string.concat(item, ".nonce")));
        uint256 count = vm.parseJsonKeys(json, item).length;
        assertEq(count, 13);
        uint256 n;
        while (vm.keyExistsJson(json, string.concat(item, ".legs[", vm.toString(n), "].token"))) ++n;
        spec.legs = new Leg[](n);
        for (uint256 j; j < n; ++j) {
            string memory leg = string.concat(item, ".legs[", vm.toString(j), "]");
            spec.legs[j] = Leg(
                vm.parseJsonAddress(json, string.concat(leg, ".token")),
                uint16(vm.parseJsonUint(json, string.concat(leg, ".weightBps"))),
                uint128(vm.parseJsonUint(json, string.concat(leg, ".minOutPerSlice"))),
                uint24(vm.parseJsonUint(json, string.concat(leg, ".fee1"))),
                int24(vm.parseJsonInt(json, string.concat(leg, ".tick1"))),
                vm.parseJsonAddress(json, string.concat(leg, ".hooks1")),
                uint24(vm.parseJsonUint(json, string.concat(leg, ".fee2"))),
                int24(vm.parseJsonInt(json, string.concat(leg, ".tick2"))),
                vm.parseJsonAddress(json, string.concat(leg, ".hooks2"))
            );
        }
    }

    function test_CreatedPortMatchesPredictionAndHasExactRuntime() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        (address predicted, bytes32 salt) = factory.predictPort(spec);
        assertEq(salt, keccak256(abi.encode(spec)));
        address impl = factory.portImpl();
        assertEq(predicted, validator.predict(address(factory), impl, salt));
        Port port = activate(spec);
        assertEq(address(port), predicted);
        bytes memory runtime = abi.encodePacked(hex"363d3d373d3d3d363d73", impl, hex"5af43d82803e903d91602b57fd5bf3");
        assertEq(runtime.length, 45);
        assertEq(address(port).code, runtime);
        assertEq(port.salt(), salt);
    }
}
