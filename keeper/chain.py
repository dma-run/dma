"""Canonical order encoding and chain reads."""
from functools import lru_cache
import re
from typing import NamedTuple

from ethcrypto import keccak

CHAIN = 99901
ZERO = "0x" + "0" * 40
USDC = "0xb47c4c8f73f009cc0c0d3f92b388d13e293f0b65"
POOL_MANAGER = "0xe2e105d3f7209a9da11f83ccf3e7398a753823f1"
STATE_VIEW = "0x27ed73ae0652fdcf71d6793412a7525f32be9dfe"
QUOTER = "0x379f556c5a748bd7cc9baf0f7a344094ac1814f5"
MULTICALL = "0xca11bde05977b3631167028862be2a173976ca11"
WHYPE = "0xba876237b0f021a6c6d852d6c26e107997cc5e81"
HOP_ID = "0xb3032695ffb0a66e6342876dd2386835471466cb2bb70f341947d98a69e265cc"
LEG = "(address,uint16,uint128,uint24,int24,address,uint24,int24,address)"
SPEC = f"(address,address,address,uint128,uint128,uint128,uint128,uint8,uint32,uint64,bytes32,uint64,{LEG}[])"
SPEC_FIELDS = ("recipient", "refundTo", "inputToken", "principalTotal", "feeBudgetTotal", "execFeePerSlice",
               "cancelOrRefundFee", "slices", "intervalSec", "deadline", "cancelHash", "nonce")
LEG_FIELDS = ("token", "weightBps", "minOutPerSlice", "fee1", "tick1", "hooks1", "fee2", "tick2", "hooks2")


def hexed(value):
    return "0x" + value.hex()


def unhex(value):
    if not isinstance(value, str) or not value.startswith("0x") or len(value) % 2:
        raise ValueError("invalid RPC data")
    return bytes.fromhex(value[2:])


@lru_cache(maxsize=256)
def topic(signature):
    return hexed(keccak(signature.encode()))


def addr(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise ValueError("invalid address")
    return value.lower()


def word(value):
    if isinstance(value, str):
        value = unhex(value)
    if isinstance(value, bytes):
        return value.rjust(32, b"\0")
    return (value if value >= 0 else (1 << 256) + value).to_bytes(32, "big")


def integer(data, index):
    start = index * 32
    part = data[start:start + 32]
    if len(part) != 32:
        raise ValueError("truncated ABI word")
    return int.from_bytes(part, "big")


def signed(data, index):
    value = integer(data, index)
    return value if value < 2**255 else value - 2**256


def byteword(data, index):
    return word(integer(data, index))


def account(data, index):
    return hexed(byteword(data, index)[-20:])


def pad(data):
    return word(len(data)) + data + bytes(-len(data) % 32)


def calldata(name, *args):
    return topic(name)[:10] + b"".join(word(value) for value in args).hex()


def checked_int(value, bits, signed_value=False, string=False):
    if isinstance(value, str) and string and re.fullmatch(r"(?:0|[1-9][0-9]{0,38})", value):
        value = int(value)
    if type(value) is not int:
        raise ValueError("invalid integer")
    limit = 2 ** (bits - 1) if signed_value else 2 ** bits
    if not (-limit if signed_value else 0) <= value < limit:
        raise ValueError("integer outside ABI width")
    return value


def normalized_spec(value):
    if not isinstance(value, dict) or set(value) != {*SPEC_FIELDS, "legs"}:
        raise ValueError("invalid order fields")
    out = {}
    for key in SPEC_FIELDS:
        if key in SPEC_FIELDS[:3]:
            out[key] = addr(value[key])
        elif key == "cancelHash":
            if not isinstance(value[key], str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value[key]):
                raise ValueError("invalid cancellation hash")
            out[key] = value[key].lower()
        else:
            width = 8 if key == "slices" else 32 if key == "intervalSec" else 64 if key in ("deadline", "nonce") else 128
            out[key] = checked_int(value[key], width, string=width >= 64)
    if not isinstance(value["legs"], list) or not 1 <= len(value["legs"]) <= 10:
        raise ValueError("invalid leg count")
    result = []
    for leg in value["legs"]:
        if not isinstance(leg, dict) or set(leg) != set(LEG_FIELDS):
            raise ValueError("invalid leg fields")
        row = {}
        for key in LEG_FIELDS:
            if key in ("token", "hooks1", "hooks2"):
                row[key] = addr(leg[key])
            elif key in ("tick1", "tick2"):
                row[key] = checked_int(leg[key], 24, signed_value=True)
            else:
                width = 16 if key == "weightBps" else 128 if key == "minOutPerSlice" else 24
                row[key] = checked_int(leg[key], width, string=width == 128)
        result.append(row)
    out["legs"] = result
    return out


def validation_error(spec, usdc=USDC):
    if (spec["recipient"] == ZERO or spec["refundTo"] == ZERO or spec["inputToken"] != usdc
            or int(spec["cancelHash"], 16) == 0):
        return "InvalidSpec"
    count, legs = spec["slices"], spec["legs"]
    if not 1 <= count <= 24 or not 1 <= len(legs) <= 10 or count > 1 and spec["intervalSec"] < 60:
        return "InvalidSpec"
    base = spec["principalTotal"] // count
    if not base:
        return "InvalidSpec"
    execution = spec["execFeePerSlice"]
    if spec["feeBudgetTotal"] < max(count * execution, (count - 1) * execution + spec["cancelOrRefundFee"]):
        return "BudgetTooSmall"
    for leg in legs:
        if not leg["minOutPerSlice"]:
            return "ZeroMinOut"
        if leg["token"] in (ZERO, usdc) or not leg["weightBps"] or min(leg["tick1"], leg["tick2"]) <= 0:
            return "InvalidSpec"
    if len({leg["token"] for leg in legs}) != len(legs):
        return "DuplicateLegToken"
    if sum(leg["weightBps"] for leg in legs) != 10_000:
        return "InvalidSpec"
    amounts = [base * leg["weightBps"] // 10_000 for leg in legs[:-1]]
    if any(not amount for amount in amounts) or base - sum(amounts) <= 0:
        return "InvalidSpec"
    return None


def spec_tuple(spec):
    legs = spec["legs"]
    return (b"".join(word(spec[key]) for key in SPEC_FIELDS) + word(416) + word(len(legs))
            + b"".join(word(leg[key]) for leg in legs for key in LEG_FIELDS))


def decode_spec(data):
    head = {}
    for index, key in enumerate(SPEC_FIELDS):
        head[key] = (account(data, index) if index < 3 else hexed(byteword(data, index))
                     if key == "cancelHash" else integer(data, index))
    offset = integer(data, 12)
    if offset != 416:
        raise ValueError("invalid legs offset")
    length = integer(data[offset:], 0)
    if not 1 <= length <= 10:
        raise ValueError("invalid leg count")
    head["legs"] = []
    for j in range(length):
        leg = data[offset + 32 + 288*j:]
        head["legs"].append({
            key: (account(leg, i) if key in ("token", "hooks1", "hooks2") else signed(leg, i)
                  if key in ("tick1", "tick2") else integer(leg, i))
            for i, key in enumerate(LEG_FIELDS)
        })
    return normalized_spec(head)


def spec_call(name, spec, secret=None):
    if secret is None:
        return topic(f"{name}({SPEC})")[:10] + (word(32) + spec_tuple(spec)).hex()
    return topic(f"{name}({SPEC},bytes32)")[:10] + (word(64) + secret + spec_tuple(spec)).hex()


def port_address(factory, implementation, spec):
    init = bytes.fromhex("3d602d80600a3d3981f3363d3d373d3d3d363d73") + unhex(implementation)
    init += bytes.fromhex("5af43d82803e903d91602b57fd5bf3")
    salt = keccak(word(32) + spec_tuple(spec))
    return hexed(keccak(b"\xff" + unhex(factory) + salt + keccak(init))[-20:]), hexed(salt)


def call(rpc, target, data, block="latest", sender=None, fee=None):
    request = {"to": target, "data": data}
    if sender is not None:
        request["from"] = sender
    if fee is not None:
        request.update(maxFeePerGas=hex(fee), maxPriorityFeePerGas="0x0", type="0x2")
        request = simulation_request(rpc,request,fee)
    return unhex(rpc.call("eth_call", request, block))

def simulation_request(rpc, request, fee):
    # A priced call with no gas ceiling can be assessed at the entire block limit.
    available = rpc.number("eth_getBalance", request["from"], "latest")
    value = int(request.get("value","0x0"),16)
    if available < value:
        raise ValueError("transaction value exceeds available balance")
    ceiling = min(50_000_000,(available-value)//max(1,fee))
    return request | {"gas":hex(ceiling)}


def array_tail(elements):
    head = bytearray()
    position = 32 * len(elements)
    for element in elements:
        head.extend(word(position))
        position += len(element)
    return word(len(elements)) + head + b"".join(elements)


def multicall(rpc, calls, block="latest", size=60):
    def group(part):
        encoded = array_tail([word(target) + word(1) + word(96) + pad(unhex(data)) for target, data in part])
        try:
            result = call(rpc, MULTICALL, topic("aggregate3((address,bool,bytes)[])")[:10] + (word(32) + encoded).hex(), block)
            root = integer(result, 0)
            if integer(result[root:], 0) != len(part):
                raise ValueError("wrong multicall length")
            out = []
            for j in range(len(part)):
                entry = root + 32 + integer(result[root+32:], j)
                row = result[entry:]
                length_at = integer(row, 1)
                length = integer(row[length_at:], 0)
                data_at = length_at + 32
                if data_at + length > len(row):
                    raise ValueError("truncated multicall result")
                out.append((bool(integer(row, 0)), row[data_at:data_at+length]))
            return out
        except RuntimeError as exc:
            code = getattr(exc, "error", {}).get("code")
            if len(part) == 1 or code not in (-32000, -32005, -32603, 413, 504):
                raise
            mid = len(part) // 2
            return group(part[:mid]) + group(part[mid:])

    return [row for i in range(0, len(calls), size) for row in group(calls[i:i+size])]


class QuotePath(NamedTuple):
    token: str
    fee: int
    spacing: int
    hooks: str


def quote_call(path, amount):
    hop = word(ZERO) + word(3000) + word(60) + word(ZERO) + word(160) + word(0)
    leg = word(path.token) + word(path.fee) + word(path.spacing) + word(path.hooks) + word(160) + word(0)
    encoded = word(32) + word(USDC) + word(96) + word(amount) + array_tail([hop, leg])
    return topic("quoteExactInput((address,(address,uint24,int24,address,bytes)[],uint128))")[:10] + encoded.hex()


def price_sqrt(rpc, block="latest"):
    result = call(rpc, STATE_VIEW, calldata("getSlot0(bytes32)", HOP_ID), block)
    price = integer(result, 0)
    if not 0 < price < 2**160:
        raise ValueError("invalid pool price")
    return price


def cost_raw(gas, fee, sqrt):
    return (gas * fee * sqrt**2 + (1 << 192) - 1) >> 192


def profitable(reward, gas, fee, sqrt):
    return reward > 0 and reward * 10 >= 11 * cost_raw(gas, fee, sqrt)
