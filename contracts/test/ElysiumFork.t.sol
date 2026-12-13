// SPDX-License-Identifier: MIT
pragma solidity 0.8.30;

import {Test} from "forge-std/Test.sol";
import {PortFactory, LatchMissing} from "../src/PortFactory.sol";
import {PortRegistry} from "../src/PortRegistry.sol";
import {Port, BelowFloor} from "../src/Port.sol";
import {PortLens} from "../src/PortLens.sol";
import {PublicOrderSpec, Leg} from "../src/PortSpecLib.sol";
import {IERC20, TokenTransfer} from "../src/TokenTransfer.sol";
import {IPoolManager, PoolKey, SwapParams} from "../src/interfaces/IPoolManager.sol";
import {TestAsset} from "./LocalMarket.sol";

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
}

contract SellToken {
    IPoolManager private immutable manager;
    address private immutable token;
    address private immutable seller;

    constructor(IPoolManager manager_, address token_, address seller_) {
        manager = manager_;
        token = token_;
        seller = seller_;
    }

    function sell(PoolKey calldata key, uint256 amount) external {
        require(msg.sender == seller);
        manager.unlock(abi.encode(key, amount));
    }

    function unlockCallback(bytes calldata data) external returns (bytes memory) {
        require(msg.sender == address(manager));
        (PoolKey memory key, uint256 amount) = abi.decode(data, (PoolKey, uint256));
        int256 delta = manager.swap(key, SwapParams(false, -int256(amount), 1461446703485210103287273052203988822378723970341), "");
        require(int128(delta) == -int256(amount) && int128(delta >> 128) > 0);
        manager.take(address(0), seller, uint128(int128(delta >> 128)));
        manager.sync(token);
        TokenTransfer.send(token, address(manager), amount);
        manager.settle();
        return "";
    }
}

contract ElysiumForkTest is Test {
    IERC20 private constant USDC = IERC20(0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65);
    IPoolManager private constant PM = IPoolManager(0xE2e105d3F7209A9DA11f83cCf3E7398a753823F1);
    IQuoter private constant QUOTER = IQuoter(0x379F556c5a748BD7Cc9baF0F7A344094Ac1814f5);
    address private constant FUNDER = address(bytes20(hex"f70da97812cb96acdf810712aa562db8dfa3dbef"));
    address private constant KNTQ = 0xe45a355d9e9cAd2aD85F2d03E3eE3102A036acF0;
    address private constant AGI = 0x74F811F35134D73221E5491135E4C8f963316953;
    address private constant MONTRA = 0x063F7Cc5339f92a5FD7BaF3D22233044FdA1F327;
    address private constant WQQQX = 0x9039Ebd84eE2a0e198EB265E692390762995872C;
    address private constant HOOK = 0x6b1216A40B65c83e9c9e18a562C446697B8cf8EC;
    address private constant ACCOUNT_7702 = address(bytes20(hex"05176c5205ab085e063de83ab8537377e7113fe1"));
    address private constant DELEGATE = address(bytes20(hex"000000009b1d0af20d8c6d0a44e162d11f9b8f00"));
    address private constant RECIPIENT = address(0xd101);
    address private constant RETURN_TO = address(0xd102);
    address private constant KEEPER = address(0xd103);
    address private constant SELLER = address(0xd104);
    uint256 private constant THRESHOLD = 1_000_000 ether;
    bytes32 private constant SECRET = bytes32(uint256(0xabc));
    PortFactory private factory;
    PortRegistry private registry;
    PortLens private lens;
    address private setter;
    uint64 private nonce;

    event Gas(string operation, uint256 gasUsed);

    function setUp() public {
        assertEq(block.chainid, 99901);
        assertGt(USDC.balanceOf(FUNDER), 600e6);
        address existing = vm.envOr("DMA_FACTORY", address(0));
        if (existing == address(0)) {
            uint256 before = gasleft();
            factory = new PortFactory(address(USDC), address(PM), address(0), THRESHOLD);
            emit Gas("deploy PortFactory and Port", before - gasleft());
            before = gasleft();
            registry = new PortRegistry(address(factory));
            emit Gas("deploy PortRegistry", before - gasleft());
            before = gasleft();
            lens = new PortLens(address(factory));
            emit Gas("deploy PortLens", before - gasleft());
            setter = address(this);
        } else {
            factory = PortFactory(existing);
            registry = PortRegistry(vm.envAddress("DMA_REGISTRY"));
            lens = PortLens(vm.envAddress("DMA_LENS"));
            setter = factory.tokenSetter();
            assertEq(registry.portFactory(), existing);
        }
        assertEq(factory.usdc(), address(USDC));
        assertEq(factory.poolManager(), address(PM));
        assertEq(factory.latchThreshold(), THRESHOLD);
        assertEq(factory.token(), address(0));
    }

    function test_TokenlessAndLatchedLifecycles() public {
        _firstTwoStages();
    }

    function test_FullLifecycleWithRealPoolManager() public {
        require(vm.envOr("DMA_FACTORY", address(0)) == address(0));
        _firstTwoStages();
        _basket(3, false);
        _basket(10, false);
        _basket(10, true);
        _waitForFloor();
        _partialFill();
        _refundAndSweep();
        _addressProfiles();
    }

    function _firstTwoStages() private {
        _single(_leg(KNTQ, 10_000), "burst static");
        _single(_leg(AGI, 10_000), "burst dynamic");
        Leg[] memory legs = new Leg[](1);
        legs[0] = _leg(AGI, 10_000);
        PublicOrderSpec memory spec = _order(25e6, 5, legs);
        vm.expectRevert(LatchMissing.selector);
        factory.activate(spec);
        TestAsset latch = new TestAsset();
        latch.mint(RECIPIENT, THRESHOLD);
        vm.prank(setter);
        factory.setToken(address(latch));
        uint256 returnedBefore = USDC.balanceOf(RETURN_TO);
        uint256 tokenBefore = IERC20(AGI).balanceOf(RECIPIENT);
        uint256 keeperBefore = USDC.balanceOf(KEEPER);
        uint256 marketBefore = USDC.balanceOf(address(PM));
        Port port = _activate(spec, false);
        uint256 out = _checkedBurst(port, spec, "burst split");
        vm.warp(block.timestamp + spec.intervalSec);
        out += _checkedBurst(port, spec, "burst split");
        vm.prank(KEEPER);
        uint256 before = gasleft();
        port.cancel(SECRET);
        emit Gas("cancel direct", before - gasleft());
        assertEq(USDC.balanceOf(RETURN_TO) - returnedBefore, 15_100_000);
        assertEq(USDC.balanceOf(KEEPER) - keeperBefore, 150_000);
        assertEq(USDC.balanceOf(address(PM)) - marketBefore, 10e6);
        assertEq(IERC20(AGI).balanceOf(RECIPIENT) - tokenBefore, out);
        _quoteAndAccountClosed(port);
    }

    function _single(Leg memory leg, string memory label) private {
        Leg[] memory legs = new Leg[](1);
        legs[0] = leg;
        PublicOrderSpec memory spec = _order(5e6, 1, legs);
        Port port = _activate(spec, false);
        _checkedBurst(port, spec, label);
        _quoteAndAccountClosed(port);
    }

    function _basket(uint256 size, bool idleFirst) private {
        address[10] memory tokens = [
            AGI, KNTQ, WQQQX,
            address(bytes20(hex"49c08c6bb912f512a467a2973fb93cb2c91436de")),
            address(bytes20(hex"bb5629257e6a28fe3dbd8f9eb032129fe238d7b6")),
            address(bytes20(hex"6d1523348ad84210ee51d08676618ff5dd2b2819")),
            address(bytes20(hex"257db14cb416846629284864baec61f8d8000000")),
            address(bytes20(hex"5ebd8efb0ff0387702365ec0baccda20621f54eb")),
            address(bytes20(hex"5dcfb191f0cdb853bac3a6a4385e160e779e377f")),
            MONTRA
        ];
        Leg[] memory legs = new Leg[](size);
        uint256[] memory balances = new uint256[](size);
        for (uint256 i; i < size; ++i) {
            uint16 weight = size == 3 ? (i == 2 ? 2000 : 4000) : 1000;
            legs[i] = _leg(tokens[i], weight);
            balances[i] = IERC20(tokens[i]).balanceOf(RECIPIENT);
        }
        PublicOrderSpec memory spec = _order(5e6, 1, legs);
        Port port = _activate(spec, idleFirst);
        uint256 marketBefore = USDC.balanceOf(address(PM));
        uint256 keeperBefore = USDC.balanceOf(KEEPER);
        vm.prank(KEEPER);
        uint256 before = gasleft();
        uint256[] memory out = port.burst();
        emit Gas(size == 3 ? "burst 3 legs" : "burst 10 legs", before - gasleft());
        for (uint256 i; i < size; ++i) {
            assertGt(out[i], 0);
            assertEq(IERC20(tokens[i]).balanceOf(RECIPIENT) - balances[i], out[i]);
        }
        assertEq(USDC.balanceOf(address(PM)) - marketBefore, spec.principalTotal);
        assertEq(USDC.balanceOf(KEEPER) - keeperBefore, spec.execFeePerSlice);
        _quoteAndAccountClosed(port);
        if (!idleFirst && size == 10) {
            address[] memory accounts = new address[](200);
            for (uint256 i; i < accounts.length; ++i) accounts[i] = address(port);
            before = gasleft();
            PortLens.PortSummary[] memory summaries = lens.getPortsBatch(accounts);
            emit Gas("batch 200", before - gasleft());
            assertEq(summaries[199].slices, 1);
            assertEq(uint8(summaries[199].status), uint8(Port.Status.COMPLETED));
        }
    }

    function _waitForFloor() private {
        Leg[] memory legs = new Leg[](1);
        legs[0] = _leg(KNTQ, 10_000);
        PublicOrderSpec memory gain = _order(10e6, 1, legs);
        gain.recipient = SELLER;
        Port source = _activate(gain, false);
        uint256 sale = _checkedBurst(source, gain, "burst seller funding");

        PublicOrderSpec memory blocked = _order(5e6, 1, legs);
        blocked.legs[0].minOutPerSlice = uint128(_quote(legs[0], 5e6) + 1);
        Port port = _activate(blocked, true);
        uint256 balance = USDC.balanceOf(address(port));
        uint256 priorFees = USDC.balanceOf(KEEPER);
        vm.prank(KEEPER);
        vm.expectRevert(BelowFloor.selector);
        port.burst();
        assertEq(port.done(), 0);
        assertEq(port.lastBurstAt(), 0);
        assertEq(USDC.balanceOf(KEEPER), priorFees);
        assertEq(USDC.balanceOf(address(port)), balance);
        SellToken seller = new SellToken(PM, KNTQ, SELLER);
        vm.startPrank(SELLER);
        assertTrue(IERC20(KNTQ).transfer(address(seller), sale));
        seller.sell(PoolKey(address(0), KNTQ, 3000, 60, address(0)), sale);
        vm.stopPrank();
        _checkedBurst(port, blocked, "burst after price changes");
        _quoteAndAccountClosed(port);
    }

    function _partialFill() private {
        Leg[] memory legs = new Leg[](1);
        legs[0] = _leg(MONTRA, 10_000);
        PublicOrderSpec memory spec = _order(500e6, 1, legs);
        vm.expectRevert();
        QUOTER.quoteExactInput(_params(legs[0], 500e6));
        Port port = _activate(spec, false);
        vm.expectRevert(BelowFloor.selector);
        port.burst();
        assertEq(port.done(), 0);
        assertEq(USDC.balanceOf(address(port)), 500_050_000);
        vm.prank(KEEPER);
        uint256 before = gasleft();
        factory.cancel(spec, SECRET);
        emit Gas("cancel factory", before - gasleft());
        _quoteAndAccountClosed(port);
    }

    function _refundAndSweep() private {
        Leg[] memory legs = new Leg[](1);
        legs[0] = _leg(KNTQ, 10_000);
        PublicOrderSpec memory active = _order(5e6, 1, legs);
        Port port = _activate(active, false);
        PublicOrderSpec memory idle = _order(5e6, 1, legs);
        (address predicted,) = factory.predictPort(idle);
        _fund(predicted, 4e6);
        vm.warp(active.deadline);
        vm.prank(KEEPER);
        uint256 before = gasleft();
        port.refund();
        emit Gas("refund direct", before - gasleft());
        vm.prank(KEEPER);
        before = gasleft();
        Port idlePort = Port(factory.refund(idle));
        emit Gas("refund factory", before - gasleft());
        uint256 prior = USDC.balanceOf(RETURN_TO);
        _fund(address(port), 200);
        before = gasleft();
        port.sweep(address(USDC));
        emit Gas("sweep direct", before - gasleft());
        _fund(address(idlePort), 300);
        before = gasleft();
        factory.sweep(idle, address(USDC));
        emit Gas("sweep factory", before - gasleft());
        assertEq(USDC.balanceOf(RETURN_TO) - prior, 500);
        TestAsset asset = new TestAsset();
        asset.mint(address(port), 50);
        port.sweep(address(asset));
        assertEq(asset.balanceOf(RETURN_TO), 50);
        _quoteAndAccountClosed(port);
        _quoteAndAccountClosed(idlePort);
    }

    function _addressProfiles() private view {
        (uint256 size, bool is7702, address target,,,) = lens.getAddressProfile(ACCOUNT_7702);
        assertEq(size, 23);
        assertTrue(is7702);
        assertEq(target, DELEGATE);
        (size, is7702, target,,,) = lens.getAddressProfile(FUNDER);
        assertEq(size, 0);
        assertFalse(is7702);
        assertEq(target, address(0));
        (size, is7702, target,,,) = lens.getAddressProfile(address(PM));
        assertGt(size, 23);
        assertFalse(is7702);
        assertEq(target, address(0));
    }

    function _fund(address port, uint256 amount) private {
        uint256 prior = USDC.balanceOf(port);
        vm.prank(FUNDER);
        assertTrue(USDC.transfer(port, amount));
        assertEq(USDC.balanceOf(port) - prior, amount);
    }

    function _activate(PublicOrderSpec memory spec, bool idleFirst) private returns (Port port) {
        uint256 before = gasleft();
        (address account,) = registry.announce(spec);
        emit Gas("announce", before - gasleft());
        if (idleFirst) factory.sweep(spec, address(0));
        uint256 amount = uint256(spec.principalTotal) + spec.feeBudgetTotal;
        _fund(account, amount);
        before = gasleft();
        port = Port(factory.activate(spec));
        emit Gas(string.concat("activate ", vm.toString(spec.legs.length), idleFirst ? " idle" : " new"),
                 before - gasleft());
        assertEq(address(port), account);
        assertEq(USDC.balanceOf(account), amount);
    }

    function _checkedBurst(Port port, PublicOrderSpec memory spec, string memory label) private returns (uint256 out) {
        uint128 amount = spec.principalTotal / spec.slices;
        uint256 quote = _quote(spec.legs[0], amount);
        uint256 inputBefore = USDC.balanceOf(address(port));
        uint256 poolBefore = USDC.balanceOf(address(PM));
        uint256 keeperBefore = USDC.balanceOf(KEEPER);
        uint256 receivedBefore = IERC20(spec.legs[0].token).balanceOf(spec.recipient);
        vm.prank(KEEPER);
        uint256 before = gasleft();
        out = port.burst()[0];
        emit Gas(label, before - gasleft());
        assertEq(out, quote);
        assertEq(IERC20(spec.legs[0].token).balanceOf(spec.recipient) - receivedBefore, out);
        assertEq(USDC.balanceOf(address(PM)) - poolBefore, amount);
        assertEq(USDC.balanceOf(KEEPER) - keeperBefore, spec.execFeePerSlice);
        assertEq(inputBefore - USDC.balanceOf(address(port)), uint256(amount) + spec.execFeePerSlice);
    }

    function _quoteAndAccountClosed(Port port) private view {
        assertEq(USDC.balanceOf(address(port)), 0);
        assertGe(uint8(port.status()), uint8(Port.Status.COMPLETED));
    }

    function _quote(Leg memory leg, uint128 amount) private returns (uint256 quote) {
        (quote,) = QUOTER.quoteExactInput(_params(leg, amount));
    }

    function _params(Leg memory leg, uint128 amount) private pure returns (QuoteExactParams memory params) {
        params.exactCurrency = address(USDC);
        params.exactAmount = amount;
        params.path = new PathKey[](2);
        params.path[0] = PathKey(address(0), leg.fee1, leg.tickSpacing1, leg.hooks1, "");
        params.path[1] = PathKey(leg.token, leg.fee2, leg.tickSpacing2, leg.hooks2, "");
    }

    function _order(uint128 amount, uint8 slices, Leg[] memory legs) private returns (PublicOrderSpec memory) {
        return PublicOrderSpec(
            RECIPIENT, RETURN_TO, address(USDC), amount, uint128(slices) * 50_000, 50_000, 50_000, slices,
            1_200, uint64(block.timestamp + 12 hours), keccak256(abi.encodePacked(SECRET)), ++nonce, legs
        );
    }

    function _leg(address token, uint16 weight) private pure returns (Leg memory) {
        Leg memory leg = Leg(token, weight, 1, 3000, 60, address(0), 0x800000, 200, HOOK);
        if (token == KNTQ || token == WQQQX) {
            (leg.fee2, leg.tickSpacing2, leg.hooks2) = (3000, 60, address(0));
        } else if (token == MONTRA) {
            (leg.fee2, leg.tickSpacing2, leg.hooks2) = (0x800000, 50, 0x24a3605dCa5ceD3Fdacb323843A9ab0F5497faCC);
        } else if (token == address(bytes20(hex"49c08c6bb912f512a467a2973fb93cb2c91436de"))) {
            (leg.fee2, leg.tickSpacing2, leg.hooks2) = (9000, 90, address(0));
        }
        return leg;
    }
}
