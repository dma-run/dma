// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {IERC20, TokenTransfer} from "../src/TokenTransfer.sol";
import {Port} from "../src/Port.sol";
import {PoolKey, SwapParams} from "../src/interfaces/IPoolManager.sol";

contract TestAsset is IERC20 {
    enum Behavior {
        Standard,
        NoReturn,
        False,
        Revert,
        BurnRecipient
    }

    mapping(address => uint256) public balanceOf;
    Behavior public behavior;
    uint256 public tax;
    address private callback;
    bytes private callbackData;

    event Transfer(address indexed from, address indexed to, uint256 amount);

    function mint(address recipient, uint256 amount) external {
        balanceOf[recipient] += amount;
        emit Transfer(address(0), recipient, amount);
    }

    function configure(Behavior behavior_, uint256 tax_) external {
        behavior = behavior_;
        tax = tax_;
    }

    function onTransfer(address target, bytes calldata data) external {
        callback = target;
        callbackData = data;
    }

    function transfer(address recipient, uint256 amount) external returns (bool) {
        address target = callback;
        if (target != address(0)) {
            (bool success, bytes memory result) = target.call(callbackData);
            if (!success) {
                assembly ("memory-safe") {
                    revert(add(result, 32), mload(result))
                }
            }
        }
        balanceOf[msg.sender] -= amount;
        Behavior mode = behavior;
        if (mode == Behavior.BurnRecipient) balanceOf[recipient] -= 1;
        else balanceOf[recipient] += amount - amount * tax / 10_000;
        emit Transfer(msg.sender, recipient, amount);
        if (mode == Behavior.Revert) revert("transfer");
        if (mode == Behavior.NoReturn) {
            assembly ("memory-safe") { return(0, 0) }
        }
        return mode != Behavior.False;
    }
}

/// An exact-input market with a separate delta ledger and explicit net transfer behavior.
contract LocalMarket {
    mapping(bytes32 => uint256) private outputs;
    mapping(address => int256) private delta;
    address[] private touched;
    address private locker;
    address private synced;
    uint256 private syncedBalance;
    uint256 public unlocks;
    uint256 public swaps;
    uint256 public partialAt;
    uint256 public zeroAt;
    uint256 public failAt;
    uint256 public negativeAt;
    bool public skipCallback;
    bool public doubleCallback;
    bool public badSettle;
    mapping(uint256 => uint256) public inputs;
    mapping(uint256 => bytes32) public pools;

    function quote(PoolKey calldata key, uint256 output) external {
        outputs[keccak256(abi.encode(key))] = output;
    }

    function injectFault(uint256 partial_, uint256 zero_, uint256 fail_, uint256 negative_) external {
        (partialAt, zeroAt, failAt, negativeAt) = (partial_, zero_, fail_, negative_);
    }

    function configureCallback(bool skip, bool twice, bool bad) external {
        (skipCallback, doubleCallback, badSettle) = (skip, twice, bad);
    }

    function unlock(bytes calldata data) external returns (bytes memory) {
        require(locker == address(0));
        locker = msg.sender;
        ++unlocks;
        if (skipCallback) return "";
        bytes memory result = Port(locker).unlockCallback(data);
        if (doubleCallback) Port(locker).unlockCallback(data);
        for (uint256 i; i < touched.length; ++i) {
            require(delta[touched[i]] == 0, "unsettled");
        }
        delete touched;
        locker = address(0);
        return result;
    }

    function swap(PoolKey calldata key, SwapParams calldata params, bytes calldata hookData) external returns (int256) {
        require(msg.sender == locker && hookData.length == 0 && key.currency0 < key.currency1);
        require(params.amountSpecified < 0);
        bool forward = params.zeroForOne;
        require(params.sqrtPriceLimitX96 == (forward ? 4295128740 : 1461446703485210103287273052203988822378723970341));
        uint256 index = ++swaps;
        if (failAt == index) revert("swap");
        bytes32 id = keccak256(abi.encode(key));
        uint256 input = uint256(-params.amountSpecified);
        inputs[index] = input;
        pools[index] = id;
        int256 specified = params.amountSpecified + (partialAt == index ? int256(1) : int256(0));
        int256 out = int256(outputs[id] == 0 ? input : outputs[id]);
        if (zeroAt == index) out = 0;
        if (negativeAt == index) out = -1;
        require(specified >= type(int128).min && out <= type(int128).max);
        (int256 d0, int256 d1) = forward ? (specified, out) : (out, specified);
        _account(key.currency0, d0);
        _account(key.currency1, d1);
        return (d0 << 128) | int256(uint256(uint128(uint256(d1))));
    }

    function take(address asset, address recipient, uint256 amount) external {
        require(msg.sender == locker);
        _account(asset, -int256(amount));
        TokenTransfer.send(asset, recipient, amount);
    }

    function sync(address asset) external {
        require(msg.sender == locker);
        synced = asset;
        syncedBalance = IERC20(asset).balanceOf(address(this));
    }

    function settle() external returns (uint256 amount) {
        require(msg.sender == locker && synced != address(0));
        amount = IERC20(synced).balanceOf(address(this)) - syncedBalance;
        _account(synced, int256(amount));
        synced = address(0);
        if (badSettle) return amount - 1;
    }

    function _account(address asset, int256 amount) private {
        if (delta[asset] == 0) touched.push(asset);
        delta[asset] += amount;
    }
}

contract RejectNative {}

contract ForceNative {
    constructor(address payable target) payable {
        selfdestruct(target);
    }
}
