// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {StdInvariant} from "forge-std/StdInvariant.sol";
import {Vm} from "forge-std/Vm.sol";
import {LocalFixture} from "./LocalFixture.sol";
import {ForceNative, TestAsset, LocalMarket} from "./LocalMarket.sol";
import {PortFactory} from "../src/PortFactory.sol";
import {PortRegistry} from "../src/PortRegistry.sol";
import {PortLens} from "../src/PortLens.sol";
import {Port} from "../src/Port.sol";
import {PublicOrderSpec, Leg} from "../src/PortSpecLib.sol";
import {PoolKey} from "../src/interfaces/IPoolManager.sol";

contract OrderHandler {
    struct Book {
        uint256 deposits;
        uint256 invested;
        uint256 fees;
        uint256 returned;
        uint256 late;
        uint256 lateSwept;
        uint256 activeArrivals;
        uint256 executionFees;
        uint64 lastSuccessfulBurst;
    }

    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));
    bytes32 private constant TRANSFER = keccak256("Transfer(address,address,uint256)");
    PortFactory private immutable factory;
    PortRegistry private immutable registry;
    PortLens private immutable lens;
    TestAsset private immutable dollars;
    TestAsset private immutable latch;
    TestAsset private immutable stray;
    LocalMarket private immutable market;
    bytes32 private immutable secret;
    PublicOrderSpec[] private orders;
    address[] private ports;
    mapping(uint256 => Book) public books;
    mapping(address => uint256) public explicitUsdc;
    mapping(address => uint256) public explicitNative;
    uint256 public failures;
    bool public tokenWasSet;

    constructor(PortFactory factory_, PortRegistry registry_, PortLens lens_, TestAsset usdc_,
                TestAsset latch_, TestAsset stray_, LocalMarket market_, bytes32 secret_) {
        factory = factory_;
        registry = registry_;
        lens = lens_;
        dollars = usdc_;
        latch = latch_;
        stray = stray_;
        market = market_;
        secret = secret_;
    }

    function register(PublicOrderSpec calldata spec) external {
        (address account,) = factory.predictPort(spec);
        orders.push(spec);
        ports.push(account);
    }

    function deposit(uint8 index, uint8 mode, uint64 raw) external {
        uint256 i = index % orders.length;
        PublicOrderSpec storage spec = orders[i];
        uint256 total = uint256(spec.principalTotal) + spec.feeBudgetTotal;
        address port = ports[i];
        uint256 amount = mode % 4 == 0 ? total : mode % 4 == 1 ? total / 2 : mode % 4 == 2 ? total + 7 : raw % 100_000;
        dollars.mint(address(this), amount);
        require(dollars.transfer(port, amount));
        Book storage book = books[i];
        book.deposits += amount;
        uint8 beforeState = _status(port);
        if (beforeState == 1) book.activeArrivals += amount;
        if (beforeState >= 2) book.late += amount;
    }

    function announce(uint8 index) external {
        uint256 i = index % orders.length;
        _invoke(i, address(registry), abi.encodeCall(registry.announce, (orders[i])), 0);
    }

    function activate(uint8 index) external {
        uint256 i = index % orders.length;
        _invoke(i, address(factory), abi.encodeCall(factory.activate, (orders[i])), 1);
    }

    function burst(uint8 index, bool floor) external {
        uint256 i = index % orders.length;
        if (ports[i].code.length == 0) return;
        Leg storage leg = orders[i].legs[0];
        PoolKey memory key = PoolKey(address(0), leg.token, leg.fee2, leg.tickSpacing2, leg.hooks2);
        market.configure(key, LocalMarket.Route(1, 0, 0, floor, false));
        _invoke(i, ports[i], abi.encodeCall(Port.burst, ()), 2);
    }

    function cancel(uint8 index, bool correct, bool throughFactory) external {
        uint256 i = index % orders.length;
        bytes32 provided = correct ? secret : bytes32(0);
        if (throughFactory || ports[i].code.length == 0) {
            _invoke(i, address(factory), abi.encodeCall(factory.cancel, (orders[i], provided)), 3);
        } else {
            _invoke(i, ports[i], abi.encodeCall(Port.cancel, (provided)), 3);
        }
    }

    function refund(uint8 index, bool throughFactory) external {
        uint256 i = index % orders.length;
        if (throughFactory || ports[i].code.length == 0) {
            _invoke(i, address(factory), abi.encodeCall(factory.refund, (orders[i])), 4);
        } else {
            _invoke(i, ports[i], abi.encodeCall(Port.refund, ()), 4);
        }
    }

    function sweep(uint8 index, uint8 choice, bool throughFactory) external {
        uint256 i = index % orders.length;
        address asset = choice % 3 == 0 ? address(dollars) : choice % 3 == 1 ? address(stray) : address(0);
        address to = orders[i].refundTo;
        uint256 beforeBalance = to.balance;
        if (throughFactory || ports[i].code.length == 0) {
            _invoke(i, address(factory), abi.encodeCall(factory.sweep, (orders[i], asset)), 5);
        } else {
            _invoke(i, ports[i], abi.encodeCall(Port.sweep, (asset)), 5);
        }
        if (asset == address(0) && _system(to)) explicitNative[to] += to.balance - beforeBalance;
    }

    function waitForTime(uint8 index, uint32 advance, bool untilDeadline) external {
        uint256 target = orders[index % orders.length].deadline;
        if (untilDeadline && target > block.timestamp) vm.warp(target);
        else vm.warp(block.timestamp + advance % 2000);
    }

    function setToken(bool authorized) external {
        if (authorized) vm.prank(factory.tokenSetter() == address(0) ? address(this) : factory.tokenSetter());
        (bool success,) = address(factory).call(abi.encodeCall(factory.setToken, (address(latch))));
        if (success) {
            require(!tokenWasSet && factory.token() == address(latch) && factory.tokenSetter() == address(0));
            tokenWasSet = true;
        } else {
            ++failures;
        }
    }

    function moveLatch(uint8 index, bool qualify) external {
        address recipient = orders[index % orders.length].recipient;
        uint256 balance = latch.balanceOf(recipient);
        if (qualify && balance == 0) latch.mint(recipient, factory.latchThreshold());
        if (!qualify && balance != 0) {
            vm.prank(recipient);
            require(latch.transfer(address(this), balance));
        }
    }

    function strayFunds(uint8 index, uint96 raw, bool native, bool directToSystem) external {
        uint256 i = index % orders.length;
        address target = ports[i];
        if (directToSystem) {
            address[3] memory systems = [address(factory), address(registry), address(lens)];
            target = systems[index % 3];
        }
        uint256 amount = raw % 1e15;
        if (native) {
            vm.deal(address(this), amount);
            new ForceNative{value: amount}(payable(target));
            if (directToSystem) explicitNative[target] += amount;
        } else if (directToSystem) {
            dollars.mint(address(this), amount);
            require(dollars.transfer(target, amount));
            explicitUsdc[target] += amount;
        } else {
            stray.mint(target, amount);
        }
    }

    function check() external view {
        for (uint256 i; i < orders.length; ++i) _checkOrder(i);
        require(factory.token() == (tokenWasSet ? address(latch) : address(0)), "I8 token");
        if (tokenWasSet) require(factory.tokenSetter() == address(0), "I8 setter");
        address[3] memory systems = [address(factory), address(registry), address(lens)];
        for (uint256 i; i < systems.length; ++i) {
            address system = systems[i];
            require(dollars.balanceOf(system) == explicitUsdc[system] && system.balance == explicitNative[system], "I9");
        }
    }

    function _checkOrder(uint256 i) private view {
        address account = ports[i];
        PublicOrderSpec storage spec = orders[i];
        Book storage book = books[i];
        uint256 balance = dollars.balanceOf(account);
        require(book.deposits == book.invested + book.fees + book.returned + balance, "I1");
        require(book.fees <= spec.feeBudgetTotal && book.invested <= spec.principalTotal, "I2");
        if (account.code.length == 0) return;
        Port port = Port(account);
        uint8 count = port.done();
        Port.Status state = port.status();
        require(book.executionFees == uint256(count) * spec.execFeePerSlice, "I2 execution fees");
        if (state == Port.Status.ACTIVE) {
            require(balance == uint256(spec.principalTotal) - book.invested + spec.feeBudgetTotal
                - book.executionFees + book.activeArrivals, "I3");
        }
        if (uint8(state) >= 2) require(balance == book.late - book.lateSwept, "I4");
        if (port.activatedAt() == 0) require(count == 0, "I5 not activated");
        else require(count <= spec.slices && (count == spec.slices) == (state == Port.Status.COMPLETED), "I5 count");
    }

    function _invoke(uint256 i, address target, bytes memory data, uint8 op) private {
        address account = ports[i];
        uint8 beforeState = _status(account);
        vm.recordLogs();
        (bool ok,) = target.call(data);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        if (!ok) {
            ++failures;
            require(_status(account) == beforeState, "I7 revert");
            return;
        }
        uint8 afterState = _status(account);
        if (beforeState >= 2) require(beforeState == afterState, "I7 terminal");
        else if (op == 1) require(beforeState == 0 && afterState == 1, "I7 activate");
        else if (op == 2) require(beforeState == 1 && (afterState == 1 || afterState == 2), "I7 burst");
        else if (op == 3) require(afterState == 3, "I7 cancel");
        else if (op == 4) require(afterState == 4, "I7 refund");
        else require(beforeState == afterState, "I7 stable");

        Book storage book = books[i];
        if (op == 2) {
            if (book.lastSuccessfulBurst != 0) {
                require(block.timestamp - book.lastSuccessfulBurst >= orders[i].intervalSec, "I5 interval");
            }
            book.lastSuccessfulBurst = uint64(block.timestamp);
        }
        for (uint256 j; j < logs.length; ++j) _observe(i, logs[j], op, beforeState);
    }

    function _observe(uint256 i, Vm.Log memory entry, uint8 op, uint8 beforeState) private {
        if (entry.topics.length != 3 || entry.topics[0] != TRANSFER
            || address(uint160(uint256(entry.topics[1]))) != ports[i]) return;
        address to = address(uint160(uint256(entry.topics[2])));
        uint256 amount = abi.decode(entry.data, (uint256));
        Book storage book = books[i];
        if (entry.emitter == address(dollars)) {
            if (to == address(market)) {
                require(op == 2, "I6 settlement");
                book.invested += amount;
            } else if (to == address(this)) {
                require(op == 2 || op == 3 || op == 4, "I6 fees");
                book.fees += amount;
                if (op == 2) book.executionFees += amount;
            } else {
                require(to == orders[i].refundTo, "I6 return");
                book.returned += amount;
                if (op == 5 && beforeState >= 2) book.lateSwept += amount;
                if (_system(to)) explicitUsdc[to] += amount;
            }
        } else {
            require(to == orders[i].refundTo && op == 5, "I6 stray");
        }
    }

    function _status(address account) private view returns (uint8) {
        return account.code.length == 0 ? 0 : uint8(Port(account).status());
    }

    function _system(address account) private view returns (bool) {
        return account == address(factory) || account == address(registry) || account == address(lens);
    }
}

contract OrderInvariantTest is StdInvariant, LocalFixture {
    OrderHandler private handler;

    function setUp() public override {
        super.setUp();
        handler = new OrderHandler(factory, registry, lens, usdc, latch, assets[9], market, SECRET);
        for (uint64 i; i < 8; ++i) {
            PublicOrderSpec memory spec = order(i, i % 2 == 0 ? 1 : 3, i % 3 == 0 ? 2 : 1);
            spec.refundTo = i % 4 == 0 ? RETURN_TO : i % 4 == 1 ? address(factory)
                : i % 4 == 2 ? address(registry) : address(lens);
            spec.intervalSec = 60;
            spec.deadline = uint64(block.timestamp + 3600 + i * 120);
            handler.register(spec);
        }
        bytes4[] memory selectors = new bytes4[](11);
        selectors[0] = handler.deposit.selector;
        selectors[1] = handler.announce.selector;
        selectors[2] = handler.activate.selector;
        selectors[3] = handler.burst.selector;
        selectors[4] = handler.cancel.selector;
        selectors[5] = handler.refund.selector;
        selectors[6] = handler.sweep.selector;
        selectors[7] = handler.waitForTime.selector;
        selectors[8] = handler.setToken.selector;
        selectors[9] = handler.moveLatch.selector;
        selectors[10] = handler.strayFunds.selector;
        targetContract(address(handler));
        targetSelector(FuzzSelector(address(handler), selectors));
    }

    function invariant_AccountingDestinationsTimingAndMonotoneState() public view {
        handler.check();
    }
}
