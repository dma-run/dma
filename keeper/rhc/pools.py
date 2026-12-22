"""Uniswap v4 pool keys, whole-path quotes and integer spot tests."""
from dataclasses import dataclass
from functools import cached_property

from eth_abi import encode
from eth_utils import keccak

from .order import USDG, ZERO, address, uint
from .rpc import MULTI, Failure, calldata, hx, require, result, unhex

MANAGER = "0x8366a39cc670b4001a1121b8f6a443a643e40951"
QUOTER = "0x8dc178efb8111bb0973dd9d722ebeff267c98f94"
STATE = "0xf3334192d15450cdd385c8b70e03f9a6bd9e673b"
Q192 = 2**192
PATH = "(address,(address,uint24,int24,address,bytes)[],uint128)"


@dataclass(frozen=True)
class Pool:
    c0: str
    c1: str
    fee: int
    tick: int
    hooks: str

    def __post_init__(self):
        require(address(self.c0, True) == self.c0 and address(self.c1) == self.c1 and self.c0 < self.c1
                and address(self.hooks, True) == self.hooks and uint(self.fee, 24) == self.fee
                and uint(self.tick, 23) == self.tick and self.tick > 0, "invalid_pool")

    @cached_property
    def id(self):
        return hx(keccak(encode(["address", "address", "uint24", "int24", "address"],
                                [self.c0, self.c1, self.fee, self.tick, self.hooks])))

    @property
    def variable(self):
        return self.fee == 0 and self.hooks != ZERO or self.fee & 0x800000 != 0

    def other(self, currency):
        require(currency in (self.c0, self.c1), "disconnected_path")
        return self.c1 if currency == self.c0 else self.c0

    def public(self):
        return dict(id=self.id, currency0=self.c0, currency1=self.c1, fee=self.fee,
                    tickSpacing=self.tick, hooks=self.hooks)

    @classmethod
    def load(cls, d):
        pool = cls(d["currency0"], d["currency1"], d["fee"], d["tickSpacing"], d["hooks"])
        require(pool.public() == d, "pool_mismatch")
        return pool

    def read(self, fn="getSlot0"):
        return STATE, calldata(fn + "(bytes32)", ["bytes32"], [unhex(self.id)])


REFERENCE = Pool(ZERO, USDG, 100, 1, ZERO)


def path(leg):
    first = leg["tickSpacing1"]
    src = ZERO if first else USDG
    last = Pool(*sorted([src, leg["token"]]), leg["fee2"], leg["tickSpacing2"], leg["hooks2"])
    if first:
        return Pool(ZERO, USDG, leg["fee1"], first, leg["hooks1"]), last
    return (last,)


def quote_data(route, raw):
    currency, hops = USDG, []
    for pool in route:
        currency = pool.other(currency)
        hops.append((currency, pool.fee, pool.tick, pool.hooks, b""))
    return calldata("quoteExactInput(" + PATH + ")", [PATH], [(USDG, hops, raw)])


def decode_quote(data):
    if data:
        try:
            amount, gas = result(["uint256", "uint256"], data)
            if amount > 0 and gas > 0:
                return amount
        except Failure:
            pass
    return None


def sqrt_price(data):
    if data:
        try:
            s, _, _, _ = result(["uint160", "int24", "uint24", "uint24"], data)
            return s or None
        except Failure:
            pass
    return None


def watch_prices(rpc, pools, block="latest"):
    """Fetch the block clock and every slot in one read, independent of the index's progress."""
    keys = list(dict.fromkeys([REFERENCE, *pools]))
    clock = [(MULTI, calldata(name)) for name in ("getBlockNumber()", "getCurrentBlockTimestamp()")]
    number, stamp, *values = rpc.multi(clock + [p.read() for p in keys], block, lane="price_watch")
    require(number and stamp, "clock_unknown")
    height, = result(["uint256"], number)
    timestamp, = result(["uint256"], stamp)
    require(height and timestamp, "clock_unknown")
    return height, timestamp, {p: sqrt_price(raw) for p, raw in zip(keys, values, strict=True)}


def near(legs, caps, prices, *, check_variable=False):
    """Compare raw input/output ratios without intermediate rounding."""
    ready = True
    for leg, cap in zip(legs, caps, strict=True):
        currency, num, den, variable = USDG, 1, 1, False
        for pool in path(leg):
            s = prices.get(pool)
            if not s:
                return None
            a, b = (Q192, s * s) if currency == pool.c0 else (s * s, Q192)
            num *= a
            den *= b
            currency = pool.other(currency)
            variable |= pool.variable
        if not (variable and check_variable) and num * 10**36 * 1000 > den * cap * 1015:
            ready = False
    return ready
