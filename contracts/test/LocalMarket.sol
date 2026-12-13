// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {IERC20, TokenTransfer} from "../src/TokenTransfer.sol";
import {Port} from "../src/Port.sol";
import {PoolKey, SwapParams} from "../src/interfaces/IPoolManager.sol";

contract TestAsset is IERC20 {
    enum Behavior { Standard, NoReturn, False, Revert, BurnRecipient }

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

interface ISwapObserver {
    function onSwap() external;
}

contract LocalMarket {
    struct Route {
        uint64 multiplier;
        int128 specifiedAdjustment;
        int128 outputAdjustment;
        bool partialFill;
        bool fail;
    }

    mapping(bytes32 => Route) private routes;
    mapping(address => int256) private delta;
    address[] private currencies;
    address private locker;
    address private synced;
    uint256 private syncedBalance;
    uint256[] public inputs;

    function configure(PoolKey calldata key, Route calldata route) external {
        routes[keccak256(abi.encode(key))] = route;
    }

    function inputCount() external view returns (uint256) {
        return inputs.length;
    }

    function unlock(bytes calldata data) external returns (bytes memory) {
        require(locker == address(0));
        locker = msg.sender;
        bytes memory result = Port(locker).unlockCallback(data);
        for (uint256 i; i < currencies.length; ++i) require(delta[currencies[i]] == 0, "unsettled");
        delete currencies;
        locker = address(0);
        return result;
    }

    function swap(PoolKey calldata key, SwapParams calldata params, bytes calldata hookData) external returns (int256) {
        require(msg.sender == locker && hookData.length == 0 && key.currency0 == address(0));
        require(params.amountSpecified < 0);
        Route memory route = routes[keccak256(abi.encode(key))];
        if (key.hooks != address(0)) ISwapObserver(key.hooks).onSwap();
        if (route.fail) revert("swap");
        int256 specified = params.amountSpecified + (route.partialFill ? int256(1) : int256(0));
        int256 amountOut = -specified * int256(uint256(route.multiplier == 0 ? 1 : route.multiplier));
        specified -= route.specifiedAdjustment;
        amountOut -= route.outputAdjustment;
        require(specified >= type(int128).min && specified <= type(int128).max);
        require(amountOut >= type(int128).min && amountOut <= type(int128).max);
        (int128 amount0, int128 amount1) = params.zeroForOne
            ? (int128(specified), int128(amountOut))
            : (int128(amountOut), int128(specified));
        if (!params.zeroForOne) inputs.push(uint256(-params.amountSpecified));
        _account(key.currency0, amount0);
        _account(key.currency1, amount1);
        return (int256(amount0) << 128) | int256(uint256(uint128(amount1)));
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
    }

    function _account(address asset, int256 amount) private {
        if (delta[asset] == 0) currencies.push(asset);
        delta[asset] += amount;
    }
}

contract StateObserver {
    Port private immutable port;
    uint8 private immutable expectedDone;
    uint64 private immutable expectedTime;
    Port.Status private immutable expectedStatus;
    address private immutable nestedTarget;
    bytes private nestedData;

    constructor(Port p, uint8 count, uint64 time, Port.Status status, address target, bytes memory data) {
        port = p;
        expectedDone = count;
        expectedTime = time;
        expectedStatus = status;
        nestedTarget = target;
        nestedData = data;
    }

    function onSwap() external {
        require(port.done() == expectedDone && port.lastBurstAt() == expectedTime && port.status() == expectedStatus);
        if (nestedTarget == address(0)) return;
        (bool success,) = nestedTarget.call(nestedData);
        require(!success);
        revert("nested call");
    }
}

contract RejectNative {}

contract ForceNative {
    constructor(address payable target) payable {
        selfdestruct(target);
    }
}
