"""Type-2 gas pricing and replacement bounds."""
from dataclasses import dataclass

CAP = 1_500_000_000


def ceil_ratio(value, numerator, denominator):
    return (value * numerator + denominator - 1) // denominator


def price(rpc, header=None):
    base = int((rpc.header() if header is None else header)["baseFeePerGas"], 16)
    offered = rpc.number("eth_gasPrice")
    return base, offered, max(ceil_ratio(base, 5, 4), ceil_ratio(offered, 6, 5))


def cancellation_price(original, current):
    result = max(ceil_ratio(original, 9, 8), current)
    if result > CAP:
        raise RuntimeError("replacement price exceeds the chain fee cap")
    return result


@dataclass(frozen=True)
class Budget:
    max_fee: int
    gas: int
    value: int

    @property
    def upfront(self):
        return self.value + self.gas * self.max_fee

    def params(self):
        return {"gas": hex(self.gas), "maxFeePerGas": hex(self.max_fee), "maxPriorityFeePerGas": "0x0",
                "type": "0x2", "value": hex(self.value)}


def estimate_gas(rpc, tx, max_fee, overrides=None):
    priced = dict(tx, maxFeePerGas=hex(max_fee), maxPriorityFeePerGas="0x0", type="0x2")
    params = [priced]
    if overrides is not None:
        params.extend(("latest", overrides))
    return rpc.number("eth_estimateGas", *params)


def cancellation_budget(original_fee, market_fee, estimate_for):
    fee = cancellation_price(original_fee, market_fee)
    return Budget(fee, ceil_ratio(estimate_for(fee), 5, 4), 0)


def budget(max_fee, estimate, value=0):
    cancellation_price(max_fee, max_fee)
    return Budget(max_fee, ceil_ratio(estimate, 5, 4), value)
