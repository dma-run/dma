"""Port snapshots anchored to a single block. Display states never change the ABI enum."""
from .order import port_of, slice_amounts, spec_call, wire
from .rpc import hx, require, result

SNAPSHOT = "(address,bytes32,bool,bool,uint8,uint8,uint8,uint256,uint128,uint128,uint128,uint64,uint64,uint64,uint64,bool,bool,bool,bool,uint256[])"
FIELDS = ("port salt deployed isPort status done slices usdgBalance activePrincipal minDepositTotal "
          "maxDepositTotal activatedAt lastBurstAt nextDueAt deadline specValid expired latchRequired "
          "latchSatisfied nextRequiredOuts").split()
STATUS = ("IDLE", "ACTIVE", "COMPLETED", "CANCELLED", "REFUNDED")


def interpret(spec, data, now):
    row = dict(zip(FIELDS, data, strict=True))
    row["salt"] = hx(row["salt"])
    status, done = row["status"], row["done"]
    balance, principal = row["usdgBalance"], row["activePrincipal"]
    minimum, maximum = spec["minDepositTotal"], spec["maxDepositTotal"]
    n, c = spec["slices"], spec["cancelOrRefundFee"]
    expired = now >= spec["deadline"]
    require(row["specValid"] and row["deployed"] == row["isPort"] and row["expired"] == expired and
            row["latchRequired"] == (n > 1 or len(spec["legs"]) > 1) and
            all(row[key] == spec[key] for key in ("minDepositTotal", "maxDepositTotal", "deadline", "slices")),
            "invalid_status")
    require(0 <= status <= 4 and done <= n and (status == 2) == (done == n) and
            (status != 0 or principal == 0) and (status == 0 or row["isPort"]) and
            (principal > 0 or (done == 0 and status not in (1, 2))), "invalid_status")
    if principal:
        require(minimum <= principal + spec["feeBudgetTotal"] <= maximum, "invalid_principal")
    estimated = min(balance, maximum) - spec["feeBudgetTotal"] if not status and balance >= minimum else None
    potential = principal or estimated
    eligible = status < 2 and not expired and potential and row["nextDueAt"] < spec["deadline"]
    amounts = slice_amounts(spec, potential, done) if eligible else (None, [], [], [])
    require(list(row["nextRequiredOuts"]) == amounts[3], "required_out_mismatch")
    reward = 0 if status >= 2 or not status and balance <= c else c
    sweep = ("anyone" if status >= 2 or not status and (expired or balance <= c) else
             "refundTo" if not status and balance < minimum else "blocked")
    if status >= 2:
        state = STATUS[status]
    elif expired:
        state = "EXPIRED"
    elif status:
        state = "WAITING_DUE" if row["nextDueAt"] > now else "READY"
    elif not balance:
        state = "AWAITING_DEPOSIT"
    elif balance < minimum:
        state = "UNDERFUNDED"
    elif not row["latchSatisfied"]:
        state = "LATCH_MISSING"
    else:
        state = "ARMED"
    return dict(**row, state=state, statusName=STATUS[status], estimatedPrincipal=estimated,
                shortfall=max(0, minimum - balance) if not status else 0,
                excess=max(0, balance - maximum) if not status else 0, sweepUsdg=sweep,
                closeFee=reward, closeReturn=balance - reward if status < 2 else None,
                autoCloseHold="no_reward" if status < 2 and not reward else None,
                sliceInput=amounts[0], legInputs=amounts[1], caps=amounts[2],
                cancellable=status < 2, refundable=expired and status < 2)


def decode_status(deployment, spec, raw, head):
    row = interpret(spec, result([SNAPSHOT], raw)[0], head["timestamp"])
    predicted = port_of(deployment.factory, deployment.impl, spec)
    require(row["port"] == predicted["port"] and row["salt"] == predicted["salt"], "port_mismatch")
    return row


def snapshot(rpc, deployment, spec, head):
    raw = rpc.call("eth_call", {"to": deployment.lens, "data": spec_call("getPortStatus", spec)},
                   hex(head["block"]), lane="port_status")
    return decode_status(deployment, spec, raw, head)


def public_status(spec, row, head):
    out = dict(spec=wire(spec), observed={k: head[k] for k in ("block", "hash", "timestamp")}, **row)
    for k in ("usdgBalance", "activePrincipal", "minDepositTotal", "maxDepositTotal", "activatedAt",
              "lastBurstAt", "nextDueAt", "deadline", "estimatedPrincipal", "shortfall", "excess",
              "closeFee", "closeReturn", "sliceInput"):
        if out[k] is not None:
            out[k] = str(out[k])
    for k in ("nextRequiredOuts", "legInputs", "caps"):
        out[k] = list(map(str, out[k]))
    return out
