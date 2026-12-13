// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Leg, PortSpecLib, PublicOrderSpec} from "./PortSpecLib.sol";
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
    address public immutable usdc;
    address public immutable poolManager;
    Status public status;
    uint8 public done;
    uint64 public activatedAt;
    uint64 public lastBurstAt;
    bool private initialized;
    bool private specValid;
    bytes32 public salt;
    uint256 private requiredTotal;
    PublicOrderSpec private order;

    event Burst(uint8 indexed slice, uint256 sliceUsdc, uint256[] amountsOut, address indexed keeper, uint256 keeperFee);
    event Cancelled(uint8 done, uint256 returnedToRefundTo, address indexed caller, uint256 callerFee);
    event Refunded(uint8 done, uint256 returnedToRefundTo, address indexed caller, uint256 callerFee);
    event Swept(address indexed token, address indexed refundTo, uint256 amount);

    constructor(address factory_, address usdc_, address poolManager_) {
        factory = factory_;
        usdc = usdc_;
        poolManager = poolManager_;
    }

    modifier onlyFactory() {
        if (msg.sender != factory) revert UnauthorizedFactory();
        _;
    }

    function initializeIdle(
        bytes32 salt_,
        address refundTo_,
        uint256 requiredTotal_,
        uint64 deadline_,
        bytes32 cancelHash_,
        uint128 feeBudgetTotal_,
        uint128 cancelOrRefundFee_,
        bool specValid_
    ) external onlyFactory nonReentrant {
        if (initialized) revert Ended();
        initialized = true;
        salt = salt_;
        requiredTotal = requiredTotal_;
        specValid = specValid_;
        order.refundTo = refundTo_;
        order.deadline = deadline_;
        order.cancelHash = cancelHash_;
        order.feeBudgetTotal = feeBudgetTotal_;
        order.cancelOrRefundFee = cancelOrRefundFee_;
    }

    function initializeActive(bytes32 salt_, PublicOrderSpec calldata spec)
        external onlyFactory nonReentrant returns (uint256 excessRefunded)
    {
        if (status != Status.IDLE) revert Ended();
        initialized = true;
        salt = salt_;
        order = spec;
        status = Status.ACTIVE;
        activatedAt = uint64(block.timestamp);

        excessRefunded = IERC20(usdc).balanceOf(address(this)) - PortSpecLib.requiredTotal(spec);
        TokenTransfer.send(usdc, spec.refundTo, excessRefunded);
    }

    function getSpec() external view returns (PublicOrderSpec memory) {
        return order;
    }

    function nextDueAt() public view returns (uint64) {
        if (status != Status.ACTIVE) return 0;
        if (done == 0) return activatedAt;
        uint256 due = uint256(lastBurstAt) + order.intervalSec;
        return due > type(uint64).max ? type(uint64).max : uint64(due);
    }

    function burst() external nonReentrant returns (uint256[] memory amountsOut) {
        if (status != Status.ACTIVE || block.timestamp >= order.deadline) revert Ended();
        if (done != 0 && block.timestamp < uint256(lastBurstAt) + order.intervalSec) revert NotDue();

        uint256 amount = PortSpecLib.slicePrincipal(order.principalTotal, order.slices, done);
        uint8 slice = ++done;
        lastBurstAt = uint64(block.timestamp);
        bool finalSlice = slice == order.slices;
        if (finalSlice) status = Status.COMPLETED;

        amountsOut = abi.decode(IPoolManager(poolManager).unlock(abi.encode(amount)), (uint256[]));
        uint256 keeperFee = order.execFeePerSlice;
        TokenTransfer.send(usdc, msg.sender, keeperFee);
        if (finalSlice) {
            uint256 balance = IERC20(usdc).balanceOf(address(this));
            if (balance != 0) {
                TokenTransfer.send(usdc, order.refundTo, balance);
                emit Swept(usdc, order.refundTo, balance);
            }
        }
        emit Burst(slice, amount, amountsOut, msg.sender, keeperFee);
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        if (msg.sender != poolManager) revert UnauthorizedCallback();
        uint256 slice = abi.decode(data, (uint256));
        uint256 length = order.legs.length;
        uint256[] memory amountsOut = new uint256[](length);
        uint256 remaining = slice;
        IPoolManager manager = IPoolManager(poolManager);
        address recipient = order.recipient;
        for (uint256 j; j < length; ++j) {
            Leg storage leg = order.legs[j];
            uint256 amount = j + 1 == length ? remaining : PortSpecLib.weightedAmount(slice, leg.weightBps);
            remaining -= amount;
            amountsOut[j] = _swapLeg(manager, leg, recipient, amount);
        }
        manager.sync(usdc);
        TokenTransfer.send(usdc, poolManager, slice);
        manager.settle();
        return abi.encode(amountsOut);
    }

    function _swapLeg(IPoolManager manager, Leg storage leg, address recipient, uint256 amount)
        private returns (uint256 received)
    {
        int256 delta = manager.swap(
            PoolKey(address(0), usdc, leg.fee1, leg.tickSpacing1, leg.hooks1),
            SwapParams(false, -int256(amount), MAX_SQRT_PRICE - 1),
            ""
        );
        int128 hypeOut = int128(delta >> 128);
        if (int128(delta) != -int256(amount) || hypeOut <= 0) revert BelowFloor();

        address token = leg.token;
        delta = manager.swap(
            PoolKey(address(0), token, leg.fee2, leg.tickSpacing2, leg.hooks2),
            SwapParams(true, -int256(hypeOut), MIN_SQRT_PRICE + 1),
            ""
        );
        int128 tokenOut = int128(delta);
        if (int128(delta >> 128) != -int256(hypeOut) || tokenOut <= 0) revert BelowFloor();

        uint256 beforeBalance = IERC20(token).balanceOf(recipient);
        manager.take(token, recipient, uint128(tokenOut));
        uint256 afterBalance = IERC20(token).balanceOf(recipient);
        if (afterBalance < beforeBalance) revert BelowFloor();
        received = afterBalance - beforeBalance;
        if (received < leg.minOutPerSlice) revert BelowFloor();
    }

    function cancel(bytes32 secret) external nonReentrant {
        _cancel(secret, msg.sender);
    }

    function cancelFromFactory(bytes32 secret, address feeRecipient) external onlyFactory nonReentrant {
        _cancel(secret, feeRecipient);
    }

    function refund() external nonReentrant {
        _refund(msg.sender);
    }

    function refundFromFactory(address feeRecipient) external onlyFactory nonReentrant {
        _refund(feeRecipient);
    }

    function sweep(address sweepToken) external nonReentrant {
        _sweep(sweepToken);
    }

    function sweepFromFactory(address sweepToken) external onlyFactory nonReentrant {
        _sweep(sweepToken);
    }

    function _cancel(bytes32 secret, address caller) private {
        if (!initialized) revert Ended();
        if (keccak256(abi.encodePacked(secret)) != order.cancelHash) revert BadSecret();
        _close(Status.CANCELLED, caller);
    }

    function _refund(address caller) private {
        if (!initialized) revert Ended();
        if (block.timestamp < order.deadline) revert DeadlineNotReached();
        _close(Status.REFUNDED, caller);
    }

    function _close(Status finalStatus, address caller) private {
        Status previous = status;
        if (previous != Status.ACTIVE && previous != Status.IDLE) revert Ended();
        status = finalStatus;
        uint256 balance = IERC20(usdc).balanceOf(address(this));
        uint256 fee = order.cancelOrRefundFee;
        if (previous == Status.IDLE) {
            if (fee > order.feeBudgetTotal) fee = order.feeBudgetTotal;
            if (fee > balance) fee = balance;
        }
        uint256 returned = balance - fee;
        TokenTransfer.send(usdc, caller, fee);
        TokenTransfer.send(usdc, order.refundTo, returned);
        if (finalStatus == Status.CANCELLED) emit Cancelled(done, returned, caller, fee);
        else emit Refunded(done, returned, caller, fee);
    }

    function _sweep(address asset) private {
        if (!initialized) revert Ended();
        if (asset == usdc && status == Status.ACTIVE) revert SweepNotAllowed();

        uint256 amount = asset == address(0) ? address(this).balance : IERC20(asset).balanceOf(address(this));
        if (asset == usdc && status == Status.IDLE && specValid && amount >= requiredTotal) revert SweepNotAllowed();

        address recipient = order.refundTo;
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
