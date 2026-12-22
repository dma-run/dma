// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Test} from "forge-std/Test.sol";
import {Vm} from "forge-std/Vm.sol";
import {PortFactory} from "../../src/PortFactory.sol";
import {PortRegistry} from "../../src/PortRegistry.sol";
import {Port, BelowFloor} from "../../src/Port.sol";
import {PortLens} from "../../src/PortLens.sol";
import {KeeperExecutor} from "../../src/KeeperExecutor.sol";
import {PublicOrderSpecV2, LegV2} from "../../src/PortSpecLib.sol";
import {IERC20} from "../../src/TokenTransfer.sol";
import {IPoolManager, PoolKey, SwapParams} from "../../src/interfaces/IPoolManager.sol";
import {TestAsset} from "../LocalMarket.sol";

struct PathKey {
    address intermediateCurrency;
    uint24 fee;
    int24 tickSpacing;
    address hooks;
    bytes hookData;
}

struct QuoteExactParams {
    address exactCurrency;
    PathKey[] path;
    uint128 exactAmount;
}

interface IQuoter {
    function quoteExactInput(QuoteExactParams calldata params) external returns (uint256 amountOut, uint256 gasEstimate);
    function poolManager() external view returns (address);
}

interface IToken is IERC20 {
    function decimals() external view returns (uint8);
}

interface ILaunch {
    function hookOf(address token) external view returns (address);
}

abstract contract ForkFixture is Test {
    IToken internal constant USDG = IToken(0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168);
    IPoolManager internal constant PM = IPoolManager(0x8366a39CC670B4001A1121B8F6A443A643e40951);
    IQuoter internal constant QUOTER = IQuoter(0x8Dc178eFB8111BB0973Dd9d722ebeFF267c98F94);
    address internal constant SPY = 0x117cc2133c37B721F49dE2A7a74833232B3B4C0C;
    address internal constant NVDA = 0xd0601CE157Db5bdC3162BbaC2a2C8aF5320D9EEC;
    address internal constant MU = 0xfF080c8ce2E5feadaCa0Da81314Ae59D232d4afD;
    address internal constant WEIGHTS = 0xf31edCCe6FDF5Ede55639Db1BEC71Dc59B43BaD2;
    address internal constant HOOK = 0xB496109611aAFb4F4B3792fff19F7bc80e5D65Cc;
    address internal constant RECIPIENT = address(0xa011);
    address internal constant RETURN_TO = address(0xa012);
    address internal constant KEEPER = address(0xa013);
    bytes32 internal constant SECRET = keccak256("isolated fork cancellation test");
    uint128 internal constant X = 13_924_210;
    uint128 internal constant ARRIVAL = 13_974_210;
    uint128 internal constant FEE = 50_000;

    PortFactory internal factory;
    PortRegistry internal registry;
    KeeperExecutor internal executor;
    PortLens internal lens;
    TestAsset internal latch;
    uint256 internal extraBps;

    function setUp() external {
        assertEq(block.chainid, 4663);
        assertEq(block.number, vm.envUint("RHC_FORK_BLOCK"));
        assertGt(address(USDG).code.length, 0);
        assertGt(address(PM).code.length, 0);
        assertEq(USDG.decimals(), 6);
        assertEq(QUOTER.poolManager(), address(PM));
        deal(address(USDG), address(this), 1000e6);
        factory = new PortFactory(address(USDG), address(PM), address(0), 500_000 ether);
        registry = new PortRegistry(address(factory));
        lens = new PortLens(address(factory));
        vm.prank(KEEPER);
        executor = new KeeperExecutor(address(factory));
    }

    function _latch() internal {
        latch = new TestAsset();
        latch.mint(RECIPIENT, 500_000 ether);
        factory.setToken(address(latch));
    }

    function _leg(address token, bool viaEth, bool hook) internal pure returns (LegV2 memory leg) {
        leg.token = token;
        leg.weightBps = 10_000;
        if (viaEth) {
            leg.fee1 = 100;
            leg.tickSpacing1 = 1;
        }
        if (hook) {
            leg.tickSpacing2 = 200;
            leg.hooks2 = HOOK;
        } else if (token == WEIGHTS) {
            leg.fee2 = 10000;
            leg.tickSpacing2 = 200;
        } else if (token == MU) {
            leg.fee2 = 500;
            leg.tickSpacing2 = 10;
        } else {
            leg.fee2 = 100;
            leg.tickSpacing2 = 1;
        }
    }

    function _quote(LegV2 memory leg, uint128 input) internal returns (uint256 q) {
        bool viaEth = leg.tickSpacing1 > 0;
        PathKey[] memory path = new PathKey[](viaEth ? 2 : 1);
        if (viaEth) path[0] = PathKey(address(0), leg.fee1, leg.tickSpacing1, leg.hooks1, "");
        path[path.length - 1] = PathKey(leg.token, leg.fee2, leg.tickSpacing2, leg.hooks2, "");
        (q,) = QUOTER.quoteExactInput(QuoteExactParams(address(USDG), path, input));
        assertGt(q, 0);
    }

    function _order(LegV2 memory leg) internal view returns (PublicOrderSpecV2 memory s) {
        s = PublicOrderSpecV2(
            2,
            4663,
            RECIPIENT,
            RETURN_TO,
            address(USDG),
            13_860_000,
            14e6,
            FEE,
            FEE,
            FEE,
            1,
            0,
            0,
            uint64(block.timestamp + 1 days),
            keccak256(abi.encodePacked(SECRET)),
            100,
            new LegV2[](1)
        );
        s.legs[0] = leg;
    }

    function _fund(PublicOrderSpecV2 memory s, uint256 amount) internal returns (address p) {
        (p,) = factory.predictPort(s);
        assertEq(p.code.length, 0);
        uint256 beforeBalance = USDG.balanceOf(address(this));
        assertTrue(USDG.transfer(p, amount));
        assertEq(USDG.balanceOf(address(this)), beforeBalance - amount);
        assertEq(USDG.balanceOf(p), amount);
    }

    function _atomic(PublicOrderSpecV2 memory s) internal returns (address p, uint256[] memory net) {
        vm.prank(KEEPER);
        uint256 start = gasleft();
        (p, net) = executor.activateAndBurst(s);
        emit log_named_uint("activateAndBurst gas", start - gasleft());
    }

    function _refused(PublicOrderSpecV2 memory s, address p, uint256 amount) internal {
        uint256 poolBefore = USDG.balanceOf(address(PM));
        uint256 refundBefore = USDG.balanceOf(RETURN_TO);
        uint256 feesBefore = USDG.balanceOf(address(executor));
        uint256 codeBefore = p.code.length;
        uint256[] memory tokenBefore = new uint256[](s.legs.length);
        for (uint256 i; i < s.legs.length; ++i) {
            tokenBefore[i] = IERC20(s.legs[i].token).balanceOf(RECIPIENT);
        }
        vm.prank(KEEPER);
        uint256 start = gasleft();
        (bool ok, bytes memory err) = address(executor).call(abi.encodeCall(executor.activateAndBurst, (s)));
        emit log_named_uint("BelowFloor gas", start - gasleft());
        assertFalse(ok);
        assertEq(err, abi.encodeWithSelector(BelowFloor.selector));
        assertEq(p.code.length, codeBefore);
        assertEq(USDG.balanceOf(p), amount);
        assertEq(USDG.balanceOf(address(PM)), poolBefore);
        assertEq(USDG.balanceOf(address(executor)), feesBefore);
        assertEq(USDG.balanceOf(RETURN_TO), refundBefore);
        PortLens.PortSnapshot memory state = lens.getPortStatus(s);
        assertEq(state.activePrincipal, 0);
        assertEq(state.done, 0);
        assertEq(state.activatedAt, 0);
        assertEq(uint8(state.status), uint8(Port.Status.IDLE));
        for (uint256 i; i < s.legs.length; ++i) {
            assertEq(IERC20(s.legs[i].token).balanceOf(RECIPIENT), tokenBefore[i]);
        }
    }

    function _single(LegV2 memory leg) internal {
        assertEq(IToken(leg.token).decimals(), 18);
        uint256 q = _quote(leg, X);
        uint256 notional = uint256(X) * 1e36;
        uint256 price = (notional + q - 1) / q;
        leg.maxPriceX36 = price - 1;
        PublicOrderSpecV2 memory s = _order(leg);
        uint256 snap = vm.snapshotState();
        address strict = _fund(s, ARRIVAL);
        (, bytes32 strictSalt) = factory.predictPort(s);
        uint256 need = lens.getPortStatus(s).nextRequiredOuts[0];
        assertEq(need, (notional + price - 2) / (price - 1));
        assertGt(need, q);
        _refused(s, strict, ARRIVAL);
        assertTrue(vm.revertToStateAndDelete(snap));
        s.legs[0].maxPriceX36 = price;
        (address p, bytes32 salt) = factory.predictPort(s);
        assertNotEq(p, strict);
        assertNotEq(salt, strictSalt);
        assertEq(_fund(s, ARRIVAL), p);
        assertEq(lens.getPortStatus(s).nextRequiredOuts[0], (notional + price - 1) / price);
        assertLe((notional + price - 1) / price, q);
        emit log_named_address("token", leg.token);
        emit log_named_uint("quoted raw", q);
        emit log_named_uint("P", price);
        emit log_named_uint("need at P-1", need);
        emit log_named_uint("need at P", (notional + price - 1) / price);
        _fillSingle(s, p, q);
    }

    function _fillSingle(PublicOrderSpecV2 memory s, address p, uint256 q) private {
        IERC20 target = IERC20(s.legs[0].token);
        uint256 beforeBalance = target.balanceOf(RECIPIENT);
        uint256 pm = USDG.balanceOf(address(PM));
        uint256 eth = address(PM).balance;
        if (s.legs[0].hooks2 != address(0)) vm.recordLogs();
        (address actual, uint256[] memory net) = _atomic(s);
        assertEq(actual, p);
        assertEq(p.code.length, 45);
        assertEq(Port(p).activePrincipal(), X);
        assertEq(Port(p).done(), 1);
        assertEq(uint8(Port(p).status()), uint8(Port.Status.COMPLETED));
        assertEq(USDG.balanceOf(p), 0);
        assertEq(USDG.balanceOf(address(executor)), FEE);
        assertEq(USDG.balanceOf(RETURN_TO), 0);
        assertEq(net[0], q);
        assertEq(target.balanceOf(RECIPIENT) - beforeBalance, q);
        emit log_named_uint("received raw", net[0]);
        if (s.legs[0].hooks2 == address(0)) {
            assertEq(USDG.balanceOf(address(PM)), pm + X);
            assertEq(address(PM).balance, eth);
        } else {
            _hookSettlement(s.legs[0], q);
            uint256 beforeDest = target.balanceOf(RETURN_TO);
            vm.prank(RECIPIENT);
            uint256 start = gasleft();
            assertTrue(target.transfer(RETURN_TO, q));
            emit log_named_uint("ordinary transfer gas", start - gasleft());
            assertEq(target.balanceOf(RETURN_TO), beforeDest + q);
            assertEq(target.balanceOf(RECIPIENT), beforeBalance);
        }
    }

    function _hookSettlement(LegV2 memory leg, uint256 quote) private {
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bytes32 topic = keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        uint256 input = X;
        uint256 count;
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].emitter != address(PM) || logs[i].topics[0] != topic) continue;
            (int128 d0, int128 d1,,,,) = abi.decode(logs[i].data, (int128, int128, uint160, uint128, int24, uint24));
            if (leg.tickSpacing1 > 0 && count == 0) {
                assertEq(
                    logs[i].topics[1], keccak256(abi.encode(PoolKey(address(0), address(USDG), 100, 1, address(0))))
                );
                assertEq(d1, -int256(uint256(X)));
                assertGt(d0, 0);
                input = uint128(d0);
            } else {
                bool indirect = leg.tickSpacing1 > 0;
                PoolKey memory key = indirect
                    ? PoolKey(address(0), leg.token, 0, 200, HOOK)
                    : PoolKey(leg.token, address(USDG), 0, 200, HOOK);
                assertEq(keccak256(abi.encode(key)), logs[i].topics[1]);
                // Each input-side fee rounds down independently. Never discount the Quoter result again.
                uint256 charged = input * 100 / 10_000 + input * extraBps / 10_000;
                assertEq(-int256(indirect ? d0 : d1), int256(input - charged));
                assertEq(int256(indirect ? d1 : d0), int256(quote));
                emit log_named_uint("additional bps", extraBps);
                emit log_named_uint("input fee raw", charged);
                emit log_named_bytes32("hook pool", logs[i].topics[1]);
                emit log_named_uint("hook input", input);
                emit log_named_int("pool input", -int256(indirect ? d0 : d1));
                emit log_named_int("pool output", indirect ? d1 : d0);
                emit log_named_uint("hook net", quote);
            }
            ++count;
        }
        assertEq(count, leg.tickSpacing1 > 0 ? 2 : 1);
    }
}

contract HookFork is ForkFixture {
    function _check(address target, bool viaEth, uint256 bps) private {
        extraBps = bps;
        assertEq(ILaunch(0x134216dE473810945cD63d6c874e7a5c42E64ced).hookOf(target), HOOK);
        _single(_leg(target, viaEth, true));
    }

    function testDirect300bps() external {
        _check(0x10775e5625502f56EE89c94F04D1dE5f8143b65B, false, 300);
    }

    function testViaEthBase() external {
        _check(0x8AcE89148a0A9228ad81656624d96C789f628448, true, 0);
    }

    function testViaEth200bps() external {
        _check(0x07dE9cA3a65fE3c4ED80E5139E96d146BDf13399, true, 200);
    }
}

contract MarketFork is ForkFixture {
    function testDirectSPY() external {
        _single(_leg(SPY, false, false));
    }

    function testDirectNVDA() external {
        _single(_leg(NVDA, false, false));
    }

    function testDirectMU() external {
        _single(_leg(MU, false, false));
    }

    function testTwoHopWEIGHTS() external {
        _single(_leg(WEIGHTS, true, false));
    }

    function testMixedAtomicAndPreexistingIdle() external {
        _latch();
        PublicOrderSpecV2 memory s = _order(_leg(SPY, false, false));
        s.legs = new LegV2[](2);
        s.legs[0] = _leg(SPY, false, false);
        s.legs[1] = _leg(WEIGHTS, true, false);
        uint128 x = X / 2;
        uint256 q0 = _quote(s.legs[0], x);
        uint256 q1 = _quote(s.legs[1], X - x);
        s.legs[0].weightBps = 5000;
        s.legs[1].weightBps = 5000;
        s.legs[0].maxPriceX36 = (uint256(x) * 1e36 + q0 - 1) / q0;
        s.legs[1].maxPriceX36 = (uint256(X - x) * 1e36 + q1 - 1) / q1 - 1;
        uint256 snap = vm.snapshotState();
        address p = _fund(s, ARRIVAL);
        factory.sweep(s, address(0));
        assertEq(p.code.length, 45);
        assertGt(lens.getPortStatus(s).nextRequiredOuts[1], q1);
        _refused(s, p, ARRIVAL);
        assertTrue(vm.revertToStateAndDelete(snap));
        s.legs[1].maxPriceX36++;
        p = _fund(s, ARRIVAL);
        factory.sweep(s, address(0));
        uint256 first = IERC20(SPY).balanceOf(RECIPIENT);
        uint256 second = IERC20(WEIGHTS).balanceOf(RECIPIENT);
        uint256 pool = USDG.balanceOf(address(PM));
        uint256 eth = address(PM).balance;
        (address actual, uint256[] memory net) = _atomic(s);
        assertEq(actual, p);
        assertEq(Port(p).activePrincipal(), X);
        assertEq(net[0], q0);
        assertEq(net[1], q1);
        assertEq(IERC20(SPY).balanceOf(RECIPIENT), first + q0);
        assertEq(IERC20(WEIGHTS).balanceOf(RECIPIENT), second + q1);
        assertEq(USDG.balanceOf(address(PM)), pool + X);
        assertEq(address(PM).balance, eth);
        assertEq(USDG.balanceOf(address(executor)), FEE);
        assertEq(USDG.balanceOf(p), 0);
        emit log_named_uint("mixed SPY", q0);
        emit log_named_uint("mixed WEIGHTS", q1);
    }

    function testActivatedThenDelayedDirect() external {
        LegV2 memory leg = _leg(MU, false, false);
        uint256 expected = _quote(leg, X);
        leg.maxPriceX36 = (uint256(X) * 1e36 + expected - 1) / expected;
        PublicOrderSpecV2 memory s = _order(leg);
        (address p,) = registry.announce(s);
        assertEq(_fund(s, ARRIVAL), p);
        uint256 start = gasleft();
        factory.activate(s);
        emit log_named_uint("direct activate gas", start - gasleft());
        assertEq(Port(p).activePrincipal(), X);
        assertEq(USDG.balanceOf(p), ARRIVAL);
        vm.warp(block.timestamp + 1 hours);
        vm.prank(KEEPER);
        start = gasleft();
        uint256 amount = Port(p).burst()[0];
        emit log_named_uint("direct burst gas", start - gasleft());
        assertEq(amount, expected);
        assertEq(USDG.balanceOf(KEEPER), FEE);
        assertEq(USDG.balanceOf(p), 0);
    }

    function testLadderAndCancellation() external {
        _latch();
        deal(NVDA, address(this), 1000 ether);
        LegV2 memory leg = _leg(NVDA, false, false);
        // Keep the first target just below the real price at the selected block.
        uint256 q = _quote(leg, 10e6);
        leg.maxPriceX36 = (10e42 + q - 1) / q - 1;
        PublicOrderSpecV2 memory s = _order(leg);
        s.slices = 3;
        s.stepDownBps = 50;
        s.feeBudgetTotal = 3 * FEE;
        s.minDepositTotal = 30e6;
        s.maxDepositTotal = 30_150_000;
        address p = _fund(s, 30_150_000);
        uint256 snap = vm.snapshotState();
        _refused(s, p, 30_150_000);
        vm.warp(s.deadline);
        vm.prank(KEEPER);
        uint256 start = gasleft();
        factory.refund(s);
        emit log_named_uint("unfilled refund gas", start - gasleft());
        assertEq(uint8(Port(p).status()), uint8(Port.Status.REFUNDED));
        assertEq(USDG.balanceOf(RETURN_TO), 30_100_000);
        assertEq(USDG.balanceOf(KEEPER), FEE);
        assertEq(USDG.balanceOf(p), 0);
        assertTrue(vm.revertToStateAndDelete(snap));
        for (uint8 i; i < 3; ++i) {
            _step(s, p, i);
            if (i == 0) {
                vm.prank(RECIPIENT);
                assertTrue(latch.transfer(RETURN_TO, 500_000 ether));
                assertEq(latch.balanceOf(RECIPIENT), 0);
                assertTrue(lens.getPortStatus(s).latchSatisfied);
            }
            if (i == 1) {
                snap = vm.snapshotState();
                vm.prank(KEEPER);
                start = gasleft();
                factory.cancel(s, SECRET);
                emit log_named_uint("cancel gas", start - gasleft());
                assertEq(uint8(Port(p).status()), uint8(Port.Status.CANCELLED));
                assertEq(Port(p).done(), 2);
                assertEq(USDG.balanceOf(p), 0);
                assertEq(USDG.balanceOf(RETURN_TO), 10e6);
                assertEq(USDG.balanceOf(address(executor)), FEE);
                assertEq(USDG.balanceOf(KEEPER), 2 * FEE);
                assertTrue(vm.revertToStateAndDelete(snap));
            }
        }
        assertEq(Port(p).activePrincipal(), 30e6);
        assertEq(uint8(Port(p).status()), uint8(Port.Status.COMPLETED));
        assertEq(USDG.balanceOf(address(executor)), FEE);
        assertEq(USDG.balanceOf(KEEPER), 2 * FEE);
        assertEq(USDG.balanceOf(RETURN_TO), 0);
        assertEq(USDG.balanceOf(p), 0);
    }

    function _step(PublicOrderSpecV2 memory s, address p, uint8 i) private {
        uint256 cap = s.legs[0].maxPriceX36 * (10_000 - uint256(i) * 50) / 10_000;
        uint256 need = (10e42 + cap - 1) / cap;
        assertEq(lens.getPortStatus(s).nextRequiredOuts[0], need);
        uint256 balance = USDG.balanceOf(p);
        uint256 beforeBalance = IERC20(NVDA).balanceOf(RECIPIENT);
        uint256 quote = _quote(s.legs[0], 10e6);
        assertLt(quote, need);
        if (i == 0) {
            _refused(s, p, balance);
        } else {
            uint256 fee = USDG.balanceOf(KEEPER);
            uint64 last = Port(p).lastBurstAt();
            vm.prank(KEEPER);
            uint256 start = gasleft();
            (bool ok, bytes memory err) = p.call(abi.encodeCall(Port.burst, ()));
            emit log_named_uint("burst BelowFloor gas", start - gasleft());
            assertFalse(ok);
            assertEq(err, abi.encodeWithSelector(BelowFloor.selector));
            assertEq(USDG.balanceOf(KEEPER), fee);
            assertEq(Port(p).lastBurstAt(), last);
            assertEq(Port(p).done(), i);
            assertEq(Port(p).activePrincipal(), 30e6);
            assertEq(USDG.balanceOf(p), balance);
            assertEq(IERC20(NVDA).balanceOf(RECIPIENT), beforeBalance);
        }
        emit log_named_uint("step cap", cap);
        emit log_named_uint("step need", need);
        emit log_named_uint("initial quote", quote);
        uint256 sales;
        while (quote < need) {
            require(++sales <= 200, "price movement unavailable");
            vm.recordLogs();
            PM.unlock(abi.encode(uint256(0.5 ether)));
            _checkTrade(false, 0);
            quote = _quote(s.legs[0], 10e6);
        }
        emit log_named_uint("half-unit sales", sales);
        uint256 pm = USDG.balanceOf(address(PM));
        uint256[] memory outputs;
        vm.recordLogs();
        if (i == 0) {
            (, outputs) = _atomic(s);
        } else {
            vm.prank(KEEPER);
            uint256 start = gasleft();
            outputs = Port(p).burst();
            emit log_named_uint("burst gas", start - gasleft());
        }
        assertEq(Port(p).done(), i + 1);
        _checkTrade(true, quote);
        assertEq(outputs[0], quote);
        assertGe(outputs[0], need);
        assertEq(IERC20(NVDA).balanceOf(RECIPIENT), beforeBalance + quote);
        assertEq(USDG.balanceOf(p), balance - 10e6 - FEE);
        assertEq(USDG.balanceOf(address(PM)), pm + 10e6);
        emit log_named_uint("step net", quote);
    }

    function _checkTrade(bool buy, uint256 quote) private {
        Vm.Log[] memory logs = vm.getRecordedLogs();
        bytes32 pool = keccak256(abi.encode(PoolKey(address(USDG), NVDA, 100, 1, address(0))));
        bytes32 topic = keccak256("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)");
        uint256 matches;
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].emitter != address(PM) || logs[i].topics[0] != topic) continue;
            assertEq(logs[i].topics[1], pool);
            (int128 usdg, int128 nvda,, uint128 liquidity, int24 tick, uint24 fee) =
                abi.decode(logs[i].data, (int128, int128, uint160, uint128, int24, uint24));
            assertGe(fee, 100);
            emit log_named_uint("swap fee ppm", fee);
            if (buy) {
                assertEq(usdg, -10e6);
                assertEq(int256(nvda), int256(quote));
            } else {
                assertGt(usdg, 0);
                assertEq(nvda, -0.5 ether);
                emit log_named_int("reverse sale USDG raw", usdg);
            }
            emit log_named_int(buy ? "buy end tick" : "sale end tick", tick);
            emit log_named_uint("active liquidity", liquidity);
            ++matches;
        }
        assertEq(matches, 1);
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        require(msg.sender == address(PM));
        uint256 amount = abi.decode(data, (uint256));
        int256 delta = PM.swap(
            PoolKey(address(USDG), NVDA, 100, 1, address(0)),
            SwapParams(false, -int256(amount), 1461446703485210103287273052203988822378723970341),
            ""
        );
        require(int128(delta) == -int256(amount) && int128(delta >> 128) > 0);
        PM.take(address(USDG), address(this), uint128(int128(delta >> 128)));
        PM.sync(NVDA);
        require(IERC20(NVDA).transfer(address(PM), amount));
        require(PM.settle() == amount);
        return "";
    }
}
