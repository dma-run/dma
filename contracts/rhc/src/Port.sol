// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {LegV2, PortSpecLib, PublicOrderSpecV2, InvalidSpec} from "./PortSpecLib.sol";
import {IPoolManager, PoolKey, SwapParams} from "./interfaces/IPoolManager.sol";
import {IERC20, TokenTransfer} from "./TokenTransfer.sol";
import {CallGuard} from "./CallGuard.sol";

error Ended();
error NotDue();
error BelowFloor();
error BadSecret();
error DeadlineNotReached();
error SweepNotAllowed();
error NativeTransferFailed();
error UnauthorizedFactory();
error UnauthorizedCallback();

contract Port is CallGuard {
    enum Status {
        IDLE,
        ACTIVE,
        COMPLETED,
        CANCELLED,
        REFUNDED
    }

    uint160 private constant MIN_SQRT_PRICE = 4295128739;
    uint160 private constant MAX_SQRT_PRICE = 1461446703485210103287273052203988822378723970342;

    address public immutable factory;
    address public immutable usdg;
    address public immutable poolManager;
    Status public status;
    uint8 public done;
    uint64 public activatedAt;
    uint64 public lastBurstAt;
    bool private initialized;
    bool private specValid;
    uint128 public activePrincipal;
    bytes32 public salt;
    PublicOrderSpecV2 private order;
    bool private transient awaitingCallback;

    event Burst(
        uint8 indexed slice, uint256 sliceUsdg, uint256[] amountsOut, address indexed keeper, uint256 keeperFee
    );
    event Cancelled(uint8 done, uint256 returnedToRefundTo, address indexed caller, uint256 callerFee);
    event Refunded(uint8 done, uint256 returnedToRefundTo, address indexed caller, uint256 callerFee);
    event Swept(address indexed token, address indexed refundTo, uint256 amount);

    constructor(address factory_, address usdg_, address poolManager_) {
        factory = factory_;
        usdg = usdg_;
        poolManager = poolManager_;
        // The implementation itself has no order or recovery destination.
        status = Status.COMPLETED;
    }

    modifier onlyFactory() {
        if (msg.sender != factory) revert UnauthorizedFactory();
        _;
    }

    function initializeIdle(bytes32 salt_, PublicOrderSpecV2 calldata spec, bool valid)
        external
        onlyFactory
        nonReentrant
    {
        if (initialized || status != Status.IDLE) revert Ended();
        initialized = true;
        salt = salt_;
        specValid = valid;
        if (valid) {
            order = spec;
        } else {
            // Keep recovery possible even for an oversized leg array.
            order.refundTo = spec.refundTo;
            order.cancelHash = spec.cancelHash;
            order.deadline = spec.deadline;
        }
    }

    function initializeActive(bytes32 salt_, PublicOrderSpecV2 calldata spec, uint128 principal, uint256 excess)
        external
        onlyFactory
        nonReentrant
    {
        if (status != Status.IDLE) revert Ended();
        if (initialized) {
            if (!specValid || salt != salt_) revert InvalidSpec();
        } else {
            initialized = true;
            specValid = true;
            salt = salt_;
            order = spec;
        }
        activePrincipal = principal;
        activatedAt = uint64(block.timestamp);
        status = Status.ACTIVE;
        TokenTransfer.send(usdg, order.refundTo, excess);
    }

    function getSpec() external view returns (PublicOrderSpecV2 memory) {
        return order;
    }

    function nextDueAt() external view returns (uint64) {
        if (status != Status.ACTIVE) return 0;
        if (done == 0) return activatedAt;
        uint256 due = uint256(lastBurstAt) + order.intervalSec;
        return due > type(uint64).max ? type(uint64).max : uint64(due);
    }

    function burst() external nonReentrant returns (uint256[] memory amountsOut) {
        _requireOpen();
        if (status != Status.ACTIVE || block.timestamp >= order.deadline) revert Ended();
        if (done != 0 && block.timestamp < uint256(lastBurstAt) + order.intervalSec) revert NotDue();

        uint256 amount = PortSpecLib.slicePrincipal(activePrincipal, order.slices, done);
        awaitingCallback = true;
        bytes memory result = IPoolManager(poolManager).unlock(abi.encode(amount));
        if (awaitingCallback) revert UnauthorizedCallback();
        amountsOut = abi.decode(result, (uint256[]));
        uint8 slice = ++done;
        lastBurstAt = uint64(block.timestamp);
        bool finalSlice = slice == order.slices;
        if (finalSlice) status = Status.COMPLETED;

        uint256 keeperFee = order.execFeePerSlice;
        TokenTransfer.send(usdg, msg.sender, keeperFee);
        if (finalSlice) {
            uint256 balance = IERC20(usdg).balanceOf(address(this));
            if (balance != 0) {
                TokenTransfer.send(usdg, order.refundTo, balance);
                emit Swept(usdg, order.refundTo, balance);
            }
        }
        emit Burst(slice, amount, amountsOut, msg.sender, keeperFee);
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        if (msg.sender != poolManager || !awaitingCallback) revert UnauthorizedCallback();
        awaitingCallback = false;
        uint256 slice = abi.decode(data, (uint256));
        if (slice != PortSpecLib.slicePrincipal(activePrincipal, order.slices, done)) revert UnauthorizedCallback();
        uint256 length = order.legs.length;
        uint256[] memory amountsOut = new uint256[](length);
        uint256 remaining = slice;
        IPoolManager manager = IPoolManager(poolManager);
        for (uint256 j; j < length; ++j) {
            LegV2 storage leg = order.legs[j];
            uint256 amount = j + 1 == length ? remaining : PortSpecLib.weightedAmount(slice, leg.weightBps);
            remaining -= amount;
            uint256 need = PortSpecLib.requiredOut(amount, leg.maxPriceX36, done, order.stepDownBps);
            amountsOut[j] = _swapLeg(manager, leg, amount, need);
        }
        manager.sync(usdg);
        TokenTransfer.send(usdg, poolManager, slice);
        if (manager.settle() != slice) revert BelowFloor();
        return abi.encode(amountsOut);
    }

    function _swapLeg(IPoolManager manager, LegV2 storage leg, uint256 amount, uint256 need)
        private
        returns (uint256 received)
    {
        address input = usdg;
        if (leg.tickSpacing1 > 0) {
            amount = _swap(manager, input, address(0), leg.fee1, leg.tickSpacing1, leg.hooks1, amount);
            input = address(0);
        }
        address token = leg.token;
        uint256 output = _swap(manager, input, token, leg.fee2, leg.tickSpacing2, leg.hooks2, amount);
        address recipient = order.recipient;
        uint256 beforeBalance = IERC20(token).balanceOf(recipient);
        manager.take(token, recipient, output);
        uint256 afterBalance = IERC20(token).balanceOf(recipient);
        if (afterBalance < beforeBalance) revert BelowFloor();
        received = afterBalance - beforeBalance;
        if (received < need) revert BelowFloor();
    }

    function _swap(
        IPoolManager manager,
        address input,
        address output,
        uint24 fee,
        int24 spacing,
        address hooks,
        uint256 amount
    ) private returns (uint256) {
        bool zeroForOne = input < output;
        PoolKey memory key =
            zeroForOne ? PoolKey(input, output, fee, spacing, hooks) : PoolKey(output, input, fee, spacing, hooks);
        int256 delta = manager.swap(
            key, SwapParams(zeroForOne, -int256(amount), zeroForOne ? MIN_SQRT_PRICE + 1 : MAX_SQRT_PRICE - 1), ""
        );
        int128 d0 = int128(delta >> 128);
        int128 d1 = int128(delta);
        int128 out = zeroForOne ? d1 : d0;
        if ((zeroForOne ? d0 : d1) != -int256(amount) || out <= 0) revert BelowFloor();
        return uint128(out);
    }

    function cancel(bytes32 secret) external nonReentrant {
        _cancel(secret, msg.sender);
    }

    function cancelFromFactory(bytes32 secret, address caller) external onlyFactory nonReentrant {
        _cancel(secret, caller);
    }

    function refund() external nonReentrant {
        _refund(msg.sender);
    }

    function refundFromFactory(address caller) external onlyFactory nonReentrant {
        _refund(caller);
    }

    function sweep(address asset) external nonReentrant {
        _sweep(asset, msg.sender);
    }

    function sweepFromFactory(address asset, address caller) external onlyFactory nonReentrant {
        _sweep(asset, caller);
    }

    function _requireOpen() private view {
        if (!initialized || status > Status.ACTIVE) revert Ended();
        if (block.chainid != PortSpecLib.CHAIN_ID) revert InvalidSpec();
    }

    function _cancel(bytes32 secret, address caller) private {
        _requireOpen();
        if (keccak256(abi.encodePacked(secret)) != order.cancelHash) revert BadSecret();
        _close(Status.CANCELLED, caller);
    }

    function _refund(address caller) private {
        _requireOpen();
        if (block.timestamp < order.deadline) revert DeadlineNotReached();
        _close(Status.REFUNDED, caller);
    }

    function _close(Status end, address caller) private {
        uint256 balance = IERC20(usdg).balanceOf(address(this));
        uint256 fee = order.cancelOrRefundFee;
        if (status == Status.IDLE && (!specValid || balance <= fee)) fee = 0;
        status = end;
        uint256 returned = balance - fee;
        TokenTransfer.send(usdg, caller, fee);
        TokenTransfer.send(usdg, order.refundTo, returned);
        if (end == Status.CANCELLED) emit Cancelled(done, returned, caller, fee);
        else emit Refunded(done, returned, caller, fee);
    }

    function _sweep(address asset, address caller) private {
        if (!initialized) revert Ended();
        if (block.chainid != PortSpecLib.CHAIN_ID) revert InvalidSpec();
        if (asset == usdg && status == Status.ACTIVE) revert SweepNotAllowed();

        address recipient = order.refundTo;
        uint256 amount = asset == address(0) ? address(this).balance : IERC20(asset).balanceOf(address(this));
        if (
            asset == usdg && status == Status.IDLE && specValid && block.timestamp < order.deadline
                && amount > order.cancelOrRefundFee && (amount >= order.minDepositTotal || caller != recipient)
        ) {
            revert SweepNotAllowed();
        }
        if (amount != 0) {
            if (asset == address(0)) {
                (bool success,) = recipient.call{value: amount}("");
                if (!success) revert NativeTransferFailed();
            } else {
                TokenTransfer.send(asset, recipient, amount);
            }
        }
        emit Swept(asset, recipient, amount);
    }
}
