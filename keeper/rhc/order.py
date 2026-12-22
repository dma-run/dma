"""Canonical PublicOrderSpecV2 wire format, ABI, address and accounting."""
import re

from eth_abi import encode
from eth_utils import is_checksum_address, keccak

from .rpc import CHAIN, calldata, hx, require, unhex

USDG = "0x5fc5360d0400a0fd4f2af552add042d716f1d168"
ZERO = "0x" + "00" * 20
BPS = 10000
ORDER = {
    "version": "uint8", "chainId": "uint64", "recipient": "address", "refundTo": "address",
    "inputToken": "address", "minDepositTotal": "uint128", "maxDepositTotal": "uint128",
    "feeBudgetTotal": "uint128", "execFeePerSlice": "uint128", "cancelOrRefundFee": "uint128",
    "slices": "uint8", "stepDownBps": "uint16", "intervalSec": "uint32", "deadline": "uint64",
    "cancelHash": "bytes32", "nonce": "uint64",
}
LEG = {
    "token": "address", "weightBps": "uint16", "maxPriceX36": "uint256",
    "fee1": "uint24", "tickSpacing1": "int24", "hooks1": "address",
    "fee2": "uint24", "tickSpacing2": "int24", "hooks2": "address",
}
SPEC = "(" + ",".join(ORDER.values()) + ",(" + ",".join(LEG.values()) + ")[])"


def address(s, allow_zero=False):
    raw = hx(unhex(s, 20))
    require((allow_zero or raw != ZERO) and
            (s == raw or s[2:] == raw[2:].upper() or is_checksum_address(s)), "invalid_address")
    return raw


def uint(value, bits, *, internal=False):
    if isinstance(value, str) and re.fullmatch("[0-9]{1,78}", value):
        value = int(value)
    else:
        require(type(value) is int and (internal or abs(value) < 2**53), "invalid_integer")
    require(0 <= value < 2**bits, "out_of_range")
    return value


def record(fields, data, internal):
    out = {}
    for key, typ in fields.items():
        value = data[key]
        if typ == "address":
            out[key] = address(value, allow_zero=True)
        elif typ == "bytes32":
            out[key] = hx(unhex(value, 32))
        else:
            width = int(typ.split("int")[1]) - int(typ.startswith("int"))
            out[key] = uint(value, width, internal=internal)
    return out


def minimum_budget(n, e, c):
    return max(n * e, (n - 1) * e + c)


def minimum_deposit(maximum, budget, n, weights, tolerance=100):
    require(all(type(i) is int for i in [maximum, budget, n, tolerance, *weights]) and
            0 <= budget < maximum < 2**128 and 1 <= n <= 24 and 0 <= tolerance <= BPS and
            1 <= len(weights) <= 10 and sum(weights) == BPS and min(weights) > 0, "invalid_range")
    least = budget + n * max([len(weights), *((BPS - 1) // w + 1 for w in weights[:-1])])
    require(least <= maximum, "deposit_too_small")
    return max(least, (maximum * (BPS - tolerance) + BPS - 1) // BPS)


def normalize(data, *, internal=False):
    require(isinstance(data, dict) and data.get("version") in (2, "2") and
            data.get("chainId") in (CHAIN, str(CHAIN)), "wrong_chain_or_version")
    require(set(data) == set(ORDER) | {"legs"} and isinstance(data["legs"], list) and
            1 <= len(data["legs"]) <= 10, "invalid_spec")
    s = record(ORDER, data, internal)
    require(s["inputToken"] == USDG and ZERO not in (s["recipient"], s["refundTo"]) and
            int(s["cancelHash"], 16) != 0, "invalid_spec")
    n, step = s["slices"], s["stepDownBps"]
    require(1 <= n <= 24 and (step == 0 if n == 1 else
            step <= 2000 and (n - 1) * step < BPS and (step >= 50 or s["intervalSec"] >= 60)), "invalid_spec")
    b = s["feeBudgetTotal"]
    require(b >= minimum_budget(n, s["execFeePerSlice"], s["cancelOrRefundFee"]), "budget_too_small")
    legs, seen = [], set()
    for leg in data["legs"]:
        require(isinstance(leg, dict) and set(leg) == set(LEG), "invalid_spec")
        item = record(LEG, leg, internal)
        require(item["maxPriceX36"] * (BPS - (n - 1) * step) >= BPS, "zero_price_cap")
        require(item["token"] not in (ZERO, USDG) and item["tickSpacing2"] > 0 and
                (item["tickSpacing1"] or item["fee1"] == 0 and item["hooks1"] == ZERO), "invalid_spec")
        require(item["token"] not in seen, "duplicate_token")
        seen.add(item["token"])
        legs.append(item)
    floor = minimum_deposit(s["maxDepositTotal"], b, n, [leg["weightBps"] for leg in legs], BPS)
    require(floor <= s["minDepositTotal"] <= s["maxDepositTotal"], "invalid_range")
    return {**s, "legs": legs}


def wire(spec):
    s = dict(spec)
    for k in ("deadline", "nonce", "minDepositTotal", "maxDepositTotal", "execFeePerSlice",
              "cancelOrRefundFee", "feeBudgetTotal"):
        s[k] = str(s[k])
    s["legs"] = [dict(leg, maxPriceX36=str(leg["maxPriceX36"])) for leg in s["legs"]]
    return s


def unpack_order(values):
    data = dict(zip(ORDER, values[:-1], strict=True))
    data["cancelHash"] = hx(data["cancelHash"])
    data["legs"] = [dict(zip(LEG, row, strict=True)) for row in values[-1]]
    return normalize(data, internal=True)


def as_tuple(spec):
    return (*(spec[k] if k != "cancelHash" else unhex(spec[k], 32) for k in ORDER),
            [tuple(leg[k] for k in LEG) for leg in spec["legs"]])


def spec_call(name, spec, extra_types=(), extra=()):
    types = (SPEC, *extra_types)
    return calldata(name + "(" + ",".join(types) + ")", types, (as_tuple(spec), *extra))


def clone_runtime(impl):
    return bytes.fromhex("363d3d373d3d3d363d73" + address(impl)[2:] + "5af43d82803e903d91602b57fd5bf3")


def port_of(factory, impl, spec):
    encoded = encode([SPEC], [as_tuple(normalize(spec, internal=True))])
    salt = keccak(encoded)
    init = keccak(bytes.fromhex("3d602d80600a3d3981f3") + clone_runtime(impl))
    port = hx(keccak(b"\xff" + unhex(address(factory)) + salt + init)[-20:])
    return dict(port=port, encoded=hx(encoded), salt=hx(salt), initHash=hx(init))


def slice_amounts(spec, principal, done):
    n = spec["slices"]
    require(0 <= done < n, "invalid_slice")
    base = principal // n
    amount = base if done + 1 < n else principal - base * done
    factor = BPS - done * spec["stepDownBps"]
    left, caps, inputs, outputs = amount, [], [], []
    for i, leg in enumerate(spec["legs"]):
        cap = leg["maxPriceX36"] * factor // BPS
        raw = amount * leg["weightBps"] // BPS if i + 1 < len(spec["legs"]) else left
        require(cap > 0 and raw > 0, "invalid_slice")
        left -= raw
        inputs.append(raw)
        caps.append(cap)
        outputs.append((raw * 10**36 + cap - 1) // cap)
    return amount, inputs, caps, outputs
