// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Vm} from "forge-std/Vm.sol";
import {
    LocalFixture,
    PublicOrderSpecV2,
    Port,
    PortFactory,
    KeeperExecutor,
    TestAsset,
    LocalMarket
} from "./LocalFixture.sol";
import {PortRegistry} from "../src/PortRegistry.sol";
import {LatchMissing, Underfunded} from "../src/PortFactory.sol";
import {Ended, DeadlineNotReached, NotDue, BadSecret, BelowFloor, SweepNotAllowed} from "../src/Port.sol";

/// Independent book for one live port at a time. Closed books roll over only after the last sweep.
contract OrderHandler {
    struct Book {
        uint256 balance;
        uint256 principal;
        uint256 fees;
        uint256 spent;
        uint256 deposited;
        uint256 returned;
        uint256 activated;
        uint256 last;
        uint256 done;
        bool deployed;
        Port.Status state;
    }

    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    bytes32 private immutable secret;
    PortFactory private immutable factory;
    PortRegistry private immutable registry;
    KeeperExecutor private immutable executor;
    TestAsset private immutable dollars;
    TestAsset private immutable latch;
    LocalMarket private immutable market;
    address private immutable keeper;
    address private immutable payer;
    address private immutable receiver;
    address private immutable refundAddress;
    PublicOrderSpecV2 private spec;
    Port private port;
    Book private book;
    uint256 private marketAtOpen;
    uint256 private feeAtOpen;
    uint256 private executorAtOpen;
    uint256 private refundAtOpen;
    uint256 private executorFees;
    uint256[2] private received;
    uint256[2] private outputAtOpen;
    uint256 public successes;
    uint256 public rejections;
    uint256 public fills;
    uint256 public closed;
    uint256 public atomicFills;

    constructor(
        PortFactory f,
        PortRegistry r,
        KeeperExecutor e,
        address depositor,
        bytes32 ticket,
        PublicOrderSpecV2 memory s
    ) {
        factory = f;
        registry = r;
        executor = e;
        keeper = e.owner();
        payer = depositor;
        secret = ticket;
        dollars = TestAsset(f.usdg());
        latch = TestAsset(f.token());
        market = LocalMarket(f.poolManager());
        receiver = s.recipient;
        refundAddress = s.refundTo;
    }

    function initialize(PublicOrderSpecV2 calldata s) external {
        require(address(port) == address(0));
        spec = s;
        _open();
    }

    function _open() private {
        (address p,) = factory.predictPort(spec);
        port = Port(p);
        marketAtOpen = dollars.balanceOf(address(market));
        feeAtOpen = dollars.balanceOf(keeper);
        executorAtOpen = dollars.balanceOf(address(executor));
        refundAtOpen = dollars.balanceOf(spec.refundTo);
        for (uint256 i; i < 2; ++i) {
            outputAtOpen[i] = TestAsset(spec.legs[i].token).balanceOf(receiver);
        }
        delete received;
        delete book;
        executorFees = 0;
    }

    function next(bool sameAddress, bool timed) external {
        if (book.state <= Port.Status.ACTIVE || book.balance != 0) return;
        check();
        spec.nonce++;
        spec.refundTo = sameAddress ? receiver : refundAddress;
        spec.intervalSec = timed ? 60 : 0;
        spec.deadline = uint64(block.timestamp + 3600);
        _open();
    }

    function deposit(uint8 kind, uint64 raw) external {
        uint256 amount = [
            uint256(spec.minDepositTotal) - 1,
            uint256(spec.minDepositTotal),
            uint256(spec.maxDepositTotal) + 1,
            uint256(13_974_210),
            uint256(spec.cancelOrRefundFee),
            uint256(1),
            uint256(raw) % 20e6
        ][kind % 7];
        dollars.mint(payer, amount);
        vm.prank(payer);
        require(dollars.transfer(address(port), amount));
        book.balance += amount;
        book.deposited += amount;
    }

    function moveLatch(bool qualifies) external {
        uint256 amount = latch.balanceOf(receiver);
        if (qualifies && amount == 0) latch.mint(receiver, factory.latchThreshold());
        if (!qualifies && amount != 0) {
            vm.prank(receiver);
            require(latch.transfer(address(this), amount));
        }
    }

    function time(uint32 seconds_, bool toDeadline) external {
        uint256 t = block.timestamp + seconds_ % 180;
        if (toDeadline && block.timestamp < spec.deadline) t = spec.deadline;
        vm.warp(t);
    }

    function _invoke(address caller, address target, bytes memory data, bytes4 error) private returns (bytes memory) {
        vm.prank(caller);
        (bool ok, bytes memory result) = target.call(data);
        if (error != 0) {
            require(!ok && result.length == 4 && bytes4(result) == error, "unexpected rejection");
            ++rejections;
        } else {
            require(ok, "unexpected failure");
            ++successes;
        }
        return result;
    }

    function announce() external {
        bytes memory result = _invoke(payer, address(registry), abi.encodeCall(registry.announce, (spec)), 0);
        (address predicted, bytes32 orderSalt) = abi.decode(result, (address, bytes32));
        require(predicted == address(port) && orderSalt == keccak256(abi.encode(spec)), "announcement");
    }

    function activate(bool atomic, bool refuse) external {
        bytes4 error;
        if (book.state != Port.Status.IDLE || block.timestamp >= spec.deadline) error = Ended.selector;
        else if (book.balance < spec.minDepositTotal) error = Underfunded.selector;
        else if (latch.balanceOf(receiver) < factory.latchThreshold()) error = LatchMissing.selector;
        else if (atomic && refuse) error = BelowFloor.selector;
        uint256 at = market.swaps();
        if (atomic && refuse) market.injectFault(at + 3, 0, 0, 0);
        bytes memory result = atomic
            ? _invoke(keeper, address(executor), abi.encodeCall(executor.activateAndBurst, (spec)), error)
            : _invoke(payer, address(factory), abi.encodeCall(factory.activate, (spec)), error);
        if (atomic && refuse) market.injectFault(0, 0, 0, 0);
        if (error != 0) return;
        book.deployed = true;
        book.state = Port.Status.ACTIVE;
        book.activated = block.timestamp;
        if (book.balance > spec.maxDepositTotal) {
            book.returned += book.balance - spec.maxDepositTotal;
            book.balance = spec.maxDepositTotal;
        }
        book.principal = book.balance - spec.feeBudgetTotal;
        if (atomic) {
            (address p, uint256[] memory net) = abi.decode(result, (address, uint256[]));
            require(p == address(port));
            executorFees += spec.execFeePerSlice;
            ++atomicFills;
            _fill(net, at);
        } else {
            require(abi.decode(result, (address)) == address(port));
        }
    }

    function burst(bool refuse) external {
        if (!book.deployed) return;
        bytes4 error;
        if (book.state != Port.Status.ACTIVE || block.timestamp >= spec.deadline) error = Ended.selector;
        else if (book.done > 0 && block.timestamp < book.last + spec.intervalSec) error = NotDue.selector;
        else if (refuse) error = BelowFloor.selector;
        uint256 at = market.swaps();
        if (refuse) market.injectFault(at + 3, 0, 0, 0);
        bytes memory result = _invoke(keeper, address(port), abi.encodeCall(port.burst, ()), error);
        if (refuse) market.injectFault(0, 0, 0, 0);
        if (error == 0) _fill(abi.decode(result, (uint256[])), at);
    }

    function _fill(uint256[] memory net, uint256 at) private {
        ++fills;
        uint256 base = book.principal / spec.slices;
        uint256 slice = book.done + 1 == spec.slices ? book.principal - book.spent : base;
        uint256 first = slice * spec.legs[0].weightBps / 10_000;
        require(net.length == 2 && market.swaps() == at + 3, "hop count");
        require(
            market.inputs(at + 1) == first && market.inputs(at + 2) == slice - first
                && market.inputs(at + 3) == slice - first,
            "input"
        );
        for (uint256 i; i < 2; ++i) {
            uint256 input = i == 0 ? first : slice - first;
            uint256 cap = spec.legs[i].maxPriceX36 * (10_000 - book.done * spec.stepDownBps) / 10_000;
            require(net[i] == input && net[i] * cap >= input * 1e36, "net price");
            received[i] += net[i];
        }
        book.fees += spec.execFeePerSlice;
        book.spent += slice;
        book.balance -= slice + spec.execFeePerSlice;
        ++book.done;
        book.last = block.timestamp;
        if (book.done == spec.slices) _end(Port.Status.COMPLETED, 0);
    }

    function close(bool cancel, bool correct, bool direct) external {
        bytes4 error;
        if (book.state > Port.Status.ACTIVE) error = Ended.selector;
        else if (cancel && !correct) error = BadSecret.selector;
        else if (!cancel && block.timestamp < spec.deadline) error = DeadlineNotReached.selector;
        bool forward = !direct || !book.deployed;
        bytes32 provided = correct ? secret : bytes32(0);
        if (cancel) {
            if (forward) _invoke(keeper, address(factory), abi.encodeCall(factory.cancel, (spec, provided)), error);
            else _invoke(keeper, address(port), abi.encodeCall(port.cancel, (provided)), error);
        } else {
            if (forward) _invoke(keeper, address(factory), abi.encodeCall(factory.refund, (spec)), error);
            else _invoke(keeper, address(port), abi.encodeCall(port.refund, ()), error);
        }
        if (error != 0) return;
        book.deployed = true;
        uint256 fee = spec.cancelOrRefundFee;
        if (book.state == Port.Status.IDLE && book.balance <= fee) fee = 0;
        _end(cancel ? Port.Status.CANCELLED : Port.Status.REFUNDED, fee);
    }

    function _end(Port.Status end, uint256 fee) private {
        ++closed;
        book.state = end;
        book.fees += fee;
        book.returned += book.balance - fee;
        book.balance = 0;
    }

    function sweep(bool owner, bool direct) external {
        bool allowed = book.state > Port.Status.ACTIVE
            || (book.state == Port.Status.IDLE
                && (block.timestamp >= spec.deadline
                    || book.balance <= spec.cancelOrRefundFee
                    || (owner && book.balance < spec.minDepositTotal)));
        address caller = owner ? spec.refundTo : payer;
        bytes4 error = allowed ? bytes4(0) : SweepNotAllowed.selector;
        if (direct && book.deployed) {
            _invoke(caller, address(port), abi.encodeCall(port.sweep, (address(dollars))), error);
        } else {
            _invoke(caller, address(factory), abi.encodeCall(factory.sweep, (spec, address(dollars))), error);
        }
        if (allowed) {
            book.deployed = true;
            book.returned += book.balance;
            book.balance = 0;
        }
    }

    function check() public view {
        require((address(port).code.length > 0) == book.deployed, "deployment");
        if (book.deployed) {
            require(port.done() == book.done && port.status() == book.state, "progress");
            require(port.activatedAt() == book.activated && port.lastBurstAt() == book.last, "clock");
            require(port.activePrincipal() == book.principal, "principal changed");
            require(port.salt() == keccak256(abi.encode(spec)), "commitment");
        }
        require(book.done <= spec.slices && book.fees <= spec.feeBudgetTotal && book.spent <= book.principal, "bounds");
        require(dollars.balanceOf(address(port)) == book.balance, "port balance");
        require(dollars.balanceOf(address(market)) == marketAtOpen + book.spent, "spent");
        require(dollars.balanceOf(keeper) == feeAtOpen + book.fees - executorFees, "keeper");
        require(dollars.balanceOf(address(executor)) == executorAtOpen + executorFees, "executor");
        require(dollars.balanceOf(spec.refundTo) == refundAtOpen + book.returned, "refund address");
        require(dollars.balanceOf(payer) == 0 && dollars.balanceOf(address(factory)) == 0, "residue");
        require(book.deposited == book.spent + book.fees + book.returned + book.balance, "conservation");
        for (uint256 i; i < 2; ++i) {
            require(TestAsset(spec.legs[i].token).balanceOf(receiver) == outputAtOpen[i] + received[i], "receipt");
        }
    }
}

contract InvariantTest is LocalFixture {
    OrderHandler private handler;

    function setUp() public override {
        super.setUp();
        factory.setToken(address(latch));
        PublicOrderSpecV2 memory s = order(123, 3, 2);
        s.intervalSec = 0;
        s.stepDownBps = 500;
        s.legs[0].weightBps = 3867;
        s.legs[1].weightBps = 6133;
        s.legs[0].maxPriceX36 = 2e36;
        s.legs[1].maxPriceX36 = 15e35;
        s.cancelOrRefundFee = 60_000;
        s.feeBudgetTotal = 180_000;
        handler = new OrderHandler(factory, registry, executor, PAYER, SECRET, s);
        handler.initialize(s);
        bytes4[] memory actions = new bytes4[](9);
        actions[0] = handler.deposit.selector;
        actions[1] = handler.moveLatch.selector;
        actions[2] = handler.time.selector;
        actions[3] = handler.announce.selector;
        actions[4] = handler.activate.selector;
        actions[5] = handler.burst.selector;
        actions[6] = handler.close.selector;
        actions[7] = handler.sweep.selector;
        actions[8] = handler.next.selector;
        targetContract(address(handler));
        targetSelector(FuzzSelector(address(handler), actions));
    }

    function invariantBalanceAndPrice() external view {
        handler.check();
    }

    // Foundry reports per-selector calls but not the outcome of an expected inner revert.
    // Replay a long, independently seeded sequence with outcome counters across order changes.
    function testSeededActionLedger() external {
        uint256 seed = 0x4663;
        for (uint256 i; i < 2048; ++i) {
            seed = uint256(keccak256(abi.encode(seed)));
            uint256 choice = seed % 9;
            bool a = seed & 0x10 != 0;
            bool b = seed & 0x20 != 0;
            if (choice == 0) handler.deposit(uint8(seed >> 8), uint64(seed >> 16));
            if (choice == 1) handler.moveLatch(a);
            if (choice == 2) handler.time(uint32(seed >> 32), a && b);
            if (choice == 3) handler.announce();
            if (choice == 4) handler.activate(a, b);
            if (choice == 5) handler.burst(a && b);
            if (choice == 6) handler.close(a, b, seed & 0x40 != 0);
            if (choice == 7) handler.sweep(a, b);
            if (choice == 8) handler.next(a, b);
            handler.check();
        }
        emit log_named_uint("sequence successes", handler.successes());
        emit log_named_uint("sequence rejections", handler.rejections());
        emit log_named_uint("sequence fills", handler.fills());
        emit log_named_uint("sequence atomic fills", handler.atomicFills());
        emit log_named_uint("sequence closures", handler.closed());
        assertGt(handler.fills(), 0);
        assertGt(handler.rejections(), 0);
        assertGt(handler.closed(), 0);
    }

    // Exercise every successful transition and the corresponding adverse branches independently of seed selection.
    function testHandlerCoverage() external {
        handler.deposit(0, 0);
        handler.activate(false, false);
        handler.sweep(false, false);
        handler.sweep(true, false);
        handler.check();
        handler.deposit(2, 0);
        handler.moveLatch(false);
        handler.activate(true, false);
        handler.moveLatch(true);
        handler.activate(true, true);
        handler.check();
        handler.activate(true, false);
        handler.moveLatch(false);
        handler.deposit(3, 0);
        handler.burst(true);
        handler.check();
        handler.burst(false);
        handler.close(true, false, true);
        handler.check();
        handler.close(true, true, true);
        handler.check();
        handler.deposit(1, 0);
        handler.sweep(false, true);
        handler.check();
        handler.next(true, true);
        handler.announce();
        handler.moveLatch(true);
        handler.deposit(1, 0);
        handler.activate(false, false);
        handler.burst(false);
        handler.burst(false);
        handler.time(60, false);
        handler.burst(false);
        handler.time(60, false);
        handler.burst(false);
        handler.check();
        handler.next(false, false);
        handler.deposit(3, 0);
        handler.close(false, false, false);
        handler.time(0, true);
        handler.close(false, false, false);
        handler.check();
        assertEq(handler.closed(), 3);
        assertEq(handler.fills(), 5);
        assertEq(handler.atomicFills(), 1);
        assertEq(handler.rejections(), 8);
        emit log_named_uint("successful calls", handler.successes());
        emit log_named_uint("expected rejections", handler.rejections());
        emit log_named_uint("fills", handler.fills());
        emit log_named_uint("terminal states", handler.closed());
    }
}
