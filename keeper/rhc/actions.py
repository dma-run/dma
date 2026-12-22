"""Re-evaluate each job against current chain state. The signed call is the simulated call."""
from dataclasses import dataclass, field

from eth_utils import keccak

from .index import announcement
from .order import port_of, spec_call
from .pools import Q192, REFERENCE, sqrt_price
from .rpc import calldata, hx, quantity, require, result, unhex
from .status import snapshot

CAP = 500_000_000


def price(base, suggested):
    fee = max((5 * base + 3) // 4, (6 * suggested + 4) // 5)
    require(min(base, suggested) >= 0 and 0 < fee <= CAP, "gas_cap")
    return fee


def bump(old, market):
    fee = max(market, (old * 9 + 7) // 8, old + 1)
    require(0 < fee <= CAP, "gas_cap")
    return fee


def profitable(reward, gas, fee, sqrt):
    return min(gas, fee, sqrt) > 0 and 10 * reward * Q192 >= 11 * gas * fee * sqrt**2


def market_fee(rpc, h):
    return price(h["baseFee"], rpc.number("eth_gasPrice"))


@dataclass(frozen=True)
class Job:
    kind: str
    port: str
    spec: dict = field(repr=False)
    done: int = 0
    secret: str | None = field(default=None, repr=False)

    def tx(self, d, sender, status):
        kind, spec = self.kind, self.spec
        require(port_of(d.factory, d.impl, spec)["port"] == self.port, "port_mismatch")
        if kind == "announce":
            return d.registry, spec_call("announce", spec), 0
        if kind == "cancel":
            require(hx(keccak(unhex(self.secret, 32))) == spec["cancelHash"], "bad_secret")
            return d.factory, spec_call("cancel", spec, ["bytes32"], [unhex(self.secret, 32)]), status["closeFee"]
        if kind == "refund":
            if status["status"] == 0:
                return d.factory, spec_call("refund", spec), status["closeFee"]
            return self.port, calldata("refund()"), status["closeFee"]
        if kind == "activate":
            require(sender == d.owner, "wrong_owner")
            return d.executor, spec_call("activateAndBurst", spec), spec["execFeePerSlice"]
        require(kind == "burst", "unknown_action")
        return self.port, calldata("burst()"), spec["execFeePerSlice"]


def action(row, spec, now):
    if row["status"] >= 2:
        return None
    if row["expired"]:
        return "refund" if row["usdgBalance"] else None
    if not row["status"]:
        return "activate" if row["usdgBalance"] >= spec["minDepositTotal"] else None
    return "burst" if row["nextDueAt"] <= now else None


def validate_call(job, d, status, raw):
    if job.kind == "announce":
        port, salt = result(["address", "bytes32"], raw)
        require(port == job.port and hx(salt) == status["salt"], "port_mismatch")
    elif job.kind == "activate":
        port, amounts = result(["address", "uint256[]"], raw)
        require(port == job.port and len(amounts) == len(job.spec["legs"]), "port_mismatch")
    elif job.kind == "burst":
        amounts, = result(["uint256[]"], raw)
        require(len(amounts) == len(job.spec["legs"]), "wrong_burst")
    elif job.kind == "cancel" or job.kind == "refund" and status["status"] == 0:
        require(result(["address"], raw) == (job.port,), "port_mismatch")
    else:
        require(raw == "0x", "bad_return")


def check_job(rpc, d, job, h):
    tag = hex(h["block"])
    state = snapshot(rpc, d, job.spec, h)
    require(state["port"] == job.port, "port_mismatch")
    if job.kind in ("announce", "cancel"):
        require(d.predict(rpc, job.spec, tag) == job.port, "port_mismatch")
        if job.kind == "announce":
            require(not announcement(rpc, d, job.port, h), "already_announced")
            require(not state["expired"], "expired")
            require(state["status"] == 0, "ended")
        else:
            require(state["cancellable"], "not_cancellable")
    elif job.kind == "refund":
        require(state["status"] < 2 and state["expired"], "Ended")
    else:
        require(state["status"] < 2 and not state["expired"] and state["done"] == job.done, "Ended")
        require((job.kind == "activate") == (state["status"] == 0), "Ended")
        require(state["state"] not in ("UNDERFUNDED", "AWAITING_DEPOSIT"), "Underfunded")
        require(state["state"] != "WAITING_DUE", "NotDue")
        require(state["latchSatisfied"], "LatchMissing")
    return state


@dataclass(frozen=True)
class Quote:
    to: str
    data: str = field(repr=False)
    estimate: int
    gas: int
    fee: int
    tip: int
    head: dict
    reward: int

    def tx(self, nonce):
        from .rpc import CHAIN
        return dict(to=unhex(self.to, 20), value=0, type=2, chainId=CHAIN, nonce=nonce, gas=self.gas,
                    maxFeePerGas=self.fee, maxPriorityFeePerGas=self.tip, data=unhex(self.data))

    def summary(self):
        return dict(estimate=self.estimate, gas=self.gas, fee=self.fee, tip=self.tip, reward=self.reward,
                    maximum=self.gas * self.fee, to=self.to, dataHash=hx(keccak(unhex(self.data))))


def prepare(rpc, d, sender, job, *, prior=None, replay=False, cleanup=False, simulated=None, funding=None):
    """Price, eligibility, estimate, cost and gas limits are checked even for same-byte retries."""
    h = rpc.header()
    market = market_fee(rpc, h)
    fee, tip = market, 1
    if prior and replay:
        fee, tip = prior["fee"], prior["tip"]
        require(market <= fee, "needs_replacement")
    elif prior:
        fee, tip = bump(prior["fee"], market), bump(prior["tip"], 1)
    require(0 < tip <= fee <= CAP and fee >= h["baseFee"] + tip, "gas_cap")
    if cleanup:
        target, data, reward = sender, "0x", 0
    else:
        state = check_job(rpc, d, job, h)
        target, data, reward = job.tx(d, sender, state)
        require(job.kind == "announce" or reward > 0, "no_reward")
    # A priced call without an explicit ceiling can reserve the entire Nitro block.
    balance = rpc.number("eth_getBalance", sender, "latest")
    ceiling = min(h["gasLimit"], balance // fee, 50_000_000)
    if funding and balance < 21000*fee:
        funding(21000*fee, balance)
    require(ceiling >= 21000, "insufficient_eth")
    request = {"from": sender, "to": target, "data": data, "value": "0x0", "gas": hex(ceiling),
               "maxFeePerGas": hex(fee), "maxPriorityFeePerGas": hex(tip)}
    try:
        raw = rpc.call("eth_call", request, "latest", lane="simulate")
        if not cleanup:
            validate_call(job, d, state, raw)
    finally:
        if simulated:
            simulated()
    units = quantity(rpc.call("eth_estimateGas", request, "latest", lane="estimate"))
    require(units >= 21000, "invalid_gas")
    if reward:
        to, call = REFERENCE.read()
        sqrt = sqrt_price(rpc.call("eth_call", {"to": to, "data": call}, "latest", lane="cost"))
        require(sqrt, "price_unknown")
        require(profitable(reward, units, fee, sqrt), "unprofitable")
    limit = (units * 5 + 3) // 4
    if replay:
        require(units <= prior["gas"], "needs_replacement")
        limit = prior["gas"]
    if funding and balance < limit*fee:
        funding(limit*fee, balance)
    require(limit <= ceiling, "gas_limit")
    # Hooks can depend on the caller's remaining gas. Verify the padded limit itself.
    bounded = dict(request, gas=hex(limit))
    confirmed = rpc.call("eth_call", bounded, "latest", lane="preflight")
    if not cleanup:
        validate_call(job, d, state, confirmed)
    else:
        require(confirmed == "0x", "bad_return")
    rpc.canonical(h)
    latest = rpc.header()
    require(max(latest["baseFee"] + tip, rpc.number("eth_gasPrice")) <= fee and
            limit <= latest["gasLimit"], "needs_replacement")
    if not cleanup:
        current = check_job(rpc, d, job, latest) if latest["hash"] != h["hash"] else state
        require(job.tx(d, sender, current) == (target, data, reward), "state_changed")
    return Quote(target, data, units, limit, fee, tip, latest, reward)
