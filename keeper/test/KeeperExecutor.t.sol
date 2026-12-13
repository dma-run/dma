// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LocalFixture} from "contracts/test/LocalFixture.sol";
import {KeeperExecutor} from "../onchain/KeeperExecutor.sol";
import {Port, BelowFloor} from "contracts/src/Port.sol";
import {PublicOrderSpec} from "contracts/src/PortSpecLib.sol";

contract KeeperExecutorTest is LocalFixture {
    KeeperExecutor internal exec;
    address internal constant RIVAL = address(0x7777);

    function setUp() public override {
        super.setUp();
        vm.prank(KEEPER);
        exec = new KeeperExecutor(address(factory));
    }

    function test_ActivationAndFirstSliceAreAtomicAndPayTheActivator() public {
        PublicOrderSpec memory spec = order(1, 1, 1);
        address port = fund(spec, 25_250_000);
        vm.prank(KEEPER);
        (address got,) = exec.activateAndBurst(spec);
        assertEq(got, port);
        assertEq(Port(port).done(), 1);
        assertEq(usdc.balanceOf(address(exec)), 50_000);           // slice-1 fee lands on the activator's executor
        vm.prank(RIVAL);
        vm.expectRevert();
        Port(port).burst();                                          // nothing left for a rival to take from slice 1
        vm.prank(KEEPER);
        exec.withdraw(address(0xBEEF), 50_000);
        assertEq(usdc.balanceOf(address(0xBEEF)), 50_000);
    }

    function test_FailedFirstSliceLeavesPortUnactivated() public {
        PublicOrderSpec memory spec = order(2, 1, 1);
        spec.legs[0].minOutPerSlice = type(uint128).max;             // first slice must miss its floor
        address port = fund(spec, 25_250_000);
        vm.prank(KEEPER);
        vm.expectRevert(BelowFloor.selector);
        exec.activateAndBurst(spec);
        assertEq(port.code.length, 0);                               // activation rolled back with the slice
    }

    function test_OnlyOwner() public {
        PublicOrderSpec memory spec = order(3, 1, 1);
        fund(spec, 25_250_000);
        vm.prank(RIVAL);
        vm.expectRevert(KeeperExecutor.NotOwner.selector);
        exec.activateAndBurst(spec);
        vm.prank(RIVAL);
        vm.expectRevert(KeeperExecutor.NotOwner.selector);
        exec.withdraw(RIVAL, 1);
    }
}
