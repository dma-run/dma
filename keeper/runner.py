"""Observe the chain and automate eligible orders."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import threading
import time

from budget import CAP, budget, estimate_gas, price
from chain import USDC, ZERO, account, addr, call, calldata, integer, price_sqrt, profitable, simulation_request, spec_call, unhex
from evm import template_runtime, transaction
from portindex import Deployment, PortIndex
from routing import RoutedRpc, SendRpc
from rpc import PUBLIC_RPC, Rpc, RpcError, is_loopback, write_json
from transactions import Intent, Transmitter, TxJournal
from wallets import LocalSigner

WALLET_CAP = 150_000_000_000_000_000


class InvalidExecutor(ValueError):
    pass


def check_executor(rpc, address, sender, factory, artifact_path):
    try:
        built = json.loads(artifact_path.read_bytes())
        expected = template_runtime("KeeperExecutor", {"owner": sender, "factory": factory, "usdc": USDC}, built)
    except (OSError, KeyError, ValueError, RuntimeError):
        raise InvalidExecutor("executor artifact is unavailable") from None
    actual = rpc.call("eth_getCode", address, "latest")
    if actual.lower() != expected:
        raise InvalidExecutor("executor identity mismatch")
    owner_word, factory_word = rpc.batch([
        ("eth_call", [{"to": address, "data": calldata(signature)}, "latest"])
        for signature in ("owner()", "factory()")
    ])
    if account(unhex(owner_word), 0) != sender or account(unhex(factory_word), 0) != factory:
        raise InvalidExecutor("executor identity mismatch")


def state_lock(state):
    state.mkdir(parents=True, exist_ok=True)
    stream = (state / "lock").open("a")
    try:
        fcntl.flock(stream, fcntl.LOCK_NB | fcntl.LOCK_EX)
    except BlockingIOError:
        stream.close()
        raise ValueError("state directory already in use") from None
    return stream


def authorize(args, deployment):
    if not args.send:
        return False
    if not args.keystore or args.password_fd is None:
        raise PermissionError("send mode requires an encrypted keystore and a password descriptor")
    if is_loopback(args.rpc):
        from deploy import check_anvil

        check_anvil(Rpc(args.rpc))
        return True
    if not args.authorize or os.getenv("DEPLOYMENT_SHA256") != deployment.digest:
        raise PermissionError("send mode requires the approved deployment digest and authorization")
    if not args.send_rpc or not is_loopback(args.send_rpc):
        raise PermissionError("send mode requires a dedicated loopback endpoint")
    return True


def classify(spec, row, now, margin):
    state = row["state"]
    if state > 2:
        return None
    if now >= spec["deadline"]:
        if row["usdcBalance"] <= 0:
            return None
        if state == 2:
            return "refund", spec["cancelOrRefundFee"]
        reward = min(spec["cancelOrRefundFee"], spec["feeBudgetTotal"], row["usdcBalance"])
        return "refund", reward
    if spec["deadline"] - now < margin:
        return None
    if state == 2 and row["nextDueAt"] <= now:
        return "burst", spec["execFeePerSlice"]
    if state == 1:
        return "activate", spec["execFeePerSlice"]
    return None


class Backoff:
    def __init__(self):
        self.rows = {}

    def check(self, key, fingerprint, now):
        data = self.rows.get(key)
        if data and data["fingerprint"] != fingerprint:
            self.rows.pop(key)
            return True
        return not data or now >= data["until"]

    def fail(self, key, fingerprint, now, reason):
        failures = self.rows.get(key, {}).get("failures", 0) + 1
        self.rows[key] = {"fingerprint": fingerprint, "reason": reason, "failures": failures,
                          "until": now + min(600, 30 * 2 ** min(failures - 1, 5))}

    def success(self, key):
        self.rows.pop(key, None)


def revert_tag(exc):
    if isinstance(exc, RpcError):
        data = exc.error.get("data")
        if isinstance(data, str) and data.startswith("0x") and len(data) >= 10:
            return data[:10]
        code = exc.error.get("code")
        return str(code) if isinstance(code, int) else "unavailable"
    return type(exc).__name__


class Api:
    def __init__(self, args, deployment, signer=None):
        self.args = args
        self.deployment = deployment
        self.read = RoutedRpc("keeper", args.rpc)
        self.sign_read = self.read.use("submission")
        self.signer = signer
        self.backoff = Backoff()
        self.status = {}
        self.observed = None
        self.signal = threading.Event()
        self.stopped = threading.Event()
        self.write_lock = threading.Lock()
        self.send_cycle = None
        self.sends_this_cycle = 0
        self.settled_this_cycle = set()
        self.tip = None
        self.recheck_receipts = False
        self.transmitter = None
        if signer is not None:
            send = SendRpc(self.sign_read, args.send_rpc or args.rpc, authorized=args.authorize)
            journal = TxJournal(args.state / "transactions.json", signer, "keeper")
            self.transmitter = Transmitter(self.sign_read, send, journal, activation_cap=args.failed_gas_cap,
                                           verify_send=self.verify_send)

    def verify_executor(self, rpc):
        check_executor(rpc, self.args.executor, self.args.sender, self.deployment.factory, self.args.executor_artifact)

    def verify_send(self):
        if self.sends_this_cycle >= 3:
            raise RpcError("keeper send cycle",{"code":"budget"})
        self.verify_executor(self.sign_read)
        self.sends_this_cycle += 1

    def observe(self, index):
        highest_receipt = max((row["block"] for row in self.transmitter.journal.document["receipts"].copy().values()),
                              default=-1) if self.transmitter else -1
        header = self.read.header()
        height, stamp = int(header["number"], 16), int(header["timestamp"], 16)
        reorganized = height < highest_receipt
        if self.tip:
            previous_height,previous_hash = self.tip
            reorganized |= previous_height > height or (
                previous_height == height and previous_hash != header["hash"]
                or previous_height < height and self.read.header(hex(previous_height))["hash"] != previous_hash
            )
        if reorganized:
            self.backoff.rows.clear()
            self.recheck_receipts = True
        invalid = index.scan(self.read, height)
        rows = index.refresh(self.read, height, stamp, self.args.batch, self.args.waiting)
        token = self.deployment.state(self.read, hex(height))
        sqrt = price_sqrt(self.read, hex(height))
        balance = self.read.number("eth_getBalance", self.args.sender, hex(height))
        self.tip = height,header["hash"]
        for row,_ in rows:
            marker = (row["state"],row["done"],row["usdcBalance"],token["token"])
            for operation in ("activate","burst","refund"):
                self.backoff.check(f"{row['port']}:{operation}",marker,stamp)
        self.observed = (height, stamp, sqrt, token, rows)
        self.status.update(
            observedAt=time.time(), block=height, timestamp=stamp, balance=str(balance), walletCap=str(WALLET_CAP),
            overWalletCap=balance > WALLET_CAP, invalidEvents=invalid, ports=index.total(),
            active=index.db.execute("SELECT count(*) FROM ports WHERE state=2").fetchone()[0],
            waiting=index.db.execute("SELECT count(*) FROM ports WHERE coalesce(state,0)<2 AND sleeping=0").fetchone()[0],
            rotationSeconds=int(index.meta("rotationSeconds", 0)), rpc=self.read.counts(),
        )
        self.signal.set()
        return self.observed

    def intents(self, data, fee=None, *, limit=3, skip=()):
        height, now, sqrt, factory, rows = data
        candidates = []
        order = {"burst": 0, "activate": 1, "refund": 2}
        for row, spec in rows:
            if row["port"] in skip:
                continue
            action = classify(spec, row, now, self.args.deadline_margin)
            if action is None or action[1] == 0:
                continue
            label, reward = action
            candidates.append((order[label], spec["deadline"], row["port"], label, reward, row, spec))
        if not candidates:
            return
        if fee is None:
            _, _, fee = price(self.sign_read)
            if fee * 9 > CAP * 8:
                if self.transmitter:
                    self.transmitter.blocked = "capBlocked"
                else:
                    self.status["blocked"] = "capBlocked"
                return
        price_tag = height
        attempts = 0
        for _, _, port, kind, reward, row, spec in sorted(candidates):
            fingerprint = (row["state"], row["done"], row["usdcBalance"], factory["token"])
            key = f"{port}:{kind}"
            if not self.backoff.check(key, fingerprint, now):
                continue
            attempts += 1
            if attempts > self.args.simulation_limit:
                break
            if kind == "activate":
                calldata_ = spec_call("activateAndBurst", spec)
                target = self.args.executor
            elif kind == "refund" and not row["deployed"]:
                calldata_ = spec_call("refund", spec)
                target = self.deployment.factory
            else:
                calldata_ = calldata(f"{kind}()")
                target = port
            try:
                if kind == "activate" and (spec["slices"] > 1 or len(spec["legs"]) > 1):
                    if factory["token"] == ZERO:
                        self.backoff.fail(key, fingerprint, now, "LatchMissing")
                        continue
                    data = call(self.sign_read, factory["token"], calldata("balanceOf(address)", spec["recipient"]),
                                hex(price_tag))
                    if integer(data, 0) < int(factory["latchThreshold"]):
                        self.backoff.fail(key, fingerprint, now, "LatchMissing")
                        continue
                request = transaction(self.args.sender, calldata_, target)
                response = call(self.sign_read, target, calldata_, "latest", self.args.sender, fee)
                if kind == "activate" and (len(response) < 64 or account(response, 0) != port):
                    raise ValueError("activation preflight did not identify expected port")
                gas = estimate_gas(self.sign_read, simulation_request(self.sign_read,request,fee), fee)
                if not profitable(reward, gas, fee, sqrt):
                    continue
                self.backoff.success(key)
                if limit == 0:
                    break
                limit -= 1
                yield Intent(kind, port, request, budget(fee, gas) if fee * 9 <= CAP * 8 else bumped_budget(fee, gas))
            except (RpcError, OSError, ValueError) as exc:
                if isinstance(exc, RpcError) and exc.error.get("code") == "budget":
                    raise
                self.backoff.fail(key, fingerprint, now, revert_tag(exc))

    def transmission(self, data):
        tx = self.transmitter
        _, stamp, _, _, _ = data
        if self.recheck_receipts:
            self.reconcile_receipts()
        if self.send_cycle is not data:
            self.send_cycle = data
            self.sends_this_cycle = 0
            self.settled_this_cycle.clear()
        if tx.journal.item:
            tracked = tx.journal.item["port"]
            result = tx.advance(stamp, choose=lambda fee: self.replacement(data, fee, stamp),
                                revalidate=lambda *_: None)
            if result == "mined":
                self.settled_this_cycle.add(tracked)
        if not tx.journal.item and self.sends_this_cycle < 3:
            self.status["nextIntent"] = None
            for intent in self.intents(data,skip=self.settled_this_cycle):
                self.status["nextIntent"] = {"kind":intent.kind,"port":intent.port}
                error, _ = tx.start(intent, stamp)
                if error != "daily_cap":
                    break
        ledger = tx.journal.day(stamp)
        item = tx.journal.item
        spent = sum(row["gasCost"] for row in tx.journal.document["receipts"].values()
                    if stamp-86400 < row.get("timestamp",0) <= stamp)
        balance = int(self.status.get("balance","0"))
        projected = balance/spent if spent else None
        self.status.update(
            pending=({"nonce": item["nonce"], "hashes": [a["hash"] for a in item["attempts"]],
                      "port": item["port"], "kind": item["kind"]} if item else None),
            blocked=tx.blocked, revertedToday=str(ledger["reverted"]), failedGasCap=str(self.args.failed_gas_cap),
            spentToday=str(ledger["hype"]), spentLast24Hours=str(spent), projectedDays=projected,
            lowWalletRunway=projected is not None and projected<3,
        )

    def replacement(self, data, fee, stamp):
        # Like a new send, an activation over the daily cap is skipped so other work can replace the nonce.
        tx = self.transmitter
        for intent in self.intents(data, fee, skip=self.settled_this_cycle):
            if intent.kind == "activate" and tx.journal.day(stamp)["reverted"] + intent.fees.upfront > tx.activation_cap:
                tx.blocked = "activation_daily_cap"
                continue
            return intent
        return None

    def reconcile_receipts(self):
        journal = self.transmitter.journal
        height = int(self.sign_read.header()["number"],16)
        compared = {}
        for tx_hash,receipt in tuple(journal.document["receipts"].items()):
            block = receipt["block"]
            if block < height-300:
                continue
            if block <= height and block not in compared:
                compared[block] = self.sign_read.header(hex(block))["hash"]
            if compared.get(block) != receipt["blockHash"]:
                journal.undo_receipt(tx_hash,recover_request=False)
        self.recheck_receipts = False

    def save_status(self):
        with self.write_lock:
            write_json(self.args.state / "status.json", self.status | {"backoff": self.backoff.rows.copy()})

    def worker(self):
        while not self.stopped.is_set():
            fresh = self.signal.wait(4)
            self.signal.clear()
            data = self.observed
            if data is None or self.stopped.is_set() or not (fresh or self.transmitter.journal.item):
                continue
            try:
                self.transmission(data)
            except InvalidExecutor:
                self.status["fatal"] = "executor identity mismatch"
                self.stopped.set()
            except (RpcError, RuntimeError, OSError, ValueError) as exc:
                self.status["sendError"] = revert_tag(exc)
            self.save_status()

    def withdraw(self):
        args = self.args
        if not self.transmitter or args.to is None or addr(args.to) != addr(args.confirm_to):
            raise ValueError("withdraw requires an authorized matching destination")
        recipient = addr(args.to)
        if recipient == ZERO:
            raise ValueError("withdraw destination is zero")
        self.verify_executor(self.sign_read)
        header = self.read.header()
        stamp = int(header["timestamp"], 16)
        _, _, fee = price(self.sign_read)
        source = args.executor if args.executor_balance else args.sender
        value = 0
        send_to = recipient
        if args.asset == "USDC":
            available = integer(call(self.read, USDC, calldata("balanceOf(address)", source)), 0)
            amount = available if args.all else args.amount
            send_to = args.executor if args.executor_balance else USDC
            method = "withdraw(address,uint256)" if args.executor_balance else "transfer(address,uint256)"
            data = calldata(method, recipient, amount)
        else:
            if args.executor_balance:
                raise ValueError("executor withdrawals are USDC only")
            available = self.read.number("eth_getBalance", args.sender, "latest")
            native = transaction(args.sender, "0x", recipient)
            amount = available - budget(fee, estimate_gas(self.sign_read, simulation_request(self.sign_read,native,fee), fee)).upfront if args.all else args.amount
            data, value = "0x", amount
        if amount is None or not 0 < amount <= available:
            raise ValueError("withdraw amount is outside available balance")
        request = transaction(args.sender, data, send_to, value)
        if value:
            simulated = simulation_request(self.sign_read,request,fee)
            self.sign_read.call("eth_call", simulated | {
                "maxFeePerGas":hex(fee),"maxPriorityFeePerGas":"0x0","type":"0x2",
            },"latest")
        else:
            call(self.sign_read, send_to, data, "latest", args.sender, fee)
        fees = budget(fee, estimate_gas(self.sign_read, simulation_request(self.sign_read,request,fee), fee), value)
        result, tx_hash = self.transmitter.start(Intent("withdraw", recipient, request, fees), stamp)
        print(json.dumps({"result": result, "hash": tx_hash}))
        return int(result != "accepted")


def bumped_budget(fee, gas):
    from budget import Budget, ceil_ratio
    if fee > CAP:
        raise ValueError("fee cap exceeded")
    return Budget(fee, ceil_ratio(gas, 5, 4), 0)


def options():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("run", "once", "plan", "status", "withdraw"))
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--deployment", type=Path)
    p.add_argument("--rpc", default=os.environ.get("ELYSIUM_RPC_URL", PUBLIC_RPC))
    p.add_argument("--send-rpc")
    p.add_argument("--sender", type=addr)
    p.add_argument("--executor", type=addr)
    p.add_argument("--executor-artifact", type=Path, default=Path(__file__).parent / "out/KeeperExecutor.sol/KeeperExecutor.json")
    p.add_argument("--send", action="store_true")
    p.add_argument("--authorize", action="store_true")
    p.add_argument("--keystore", type=Path)
    p.add_argument("--password-fd", type=int)
    p.add_argument("--batch", type=int, default=100)
    p.add_argument("--waiting", type=int, default=100)
    p.add_argument("--simulation-limit", type=int, default=10)
    p.add_argument("--failed-gas-cap", type=int, default=15_000_000_000_000_000)
    p.add_argument("--deadline-margin", type=int, default=30)
    p.add_argument("--asset", choices=("USDC", "HYPE"))
    size = p.add_mutually_exclusive_group()
    size.add_argument("--amount", type=int)
    size.add_argument("--all", action="store_true")
    p.add_argument("--executor-balance", action="store_true")
    p.add_argument("--to")
    p.add_argument("--confirm-to")
    return p.parse_args()


def main():
    args = options()
    if args.command == "status":
        print((args.state / "status.json").read_text())
        return 0
    if not args.deployment or not args.sender or not args.executor:
        raise ValueError("deployment, sender and executor are required")
    if args.command == "withdraw" and (not args.asset or args.to is None or args.confirm_to is None
                                       or not (args.all or args.amount is not None)):
        raise ValueError("withdraw arguments are incomplete")
    if min(args.batch, args.waiting, args.simulation_limit) < 1:
        raise ValueError("invalid batch settings")
    with state_lock(args.state):
        deployment = Deployment.load(args.deployment)
        allowed = authorize(args, deployment) and args.command != "plan"
        signer = LocalSigner.from_fd(args.keystore, args.password_fd) if allowed else None
        if signer and signer.address != args.sender:
            raise ValueError("signer does not match sender")
        api = Api(args, deployment, signer)
        deployment.verify(api.read)
        api.verify_executor(api.read)
        if args.command == "withdraw":
            return api.withdraw()
        index = PortIndex(args.state / "ports.db", deployment)
        if args.command != "run":
            data = api.observe(index)
            if api.transmitter:
                api.transmission(data)
            else:
                api.status["plan"] = [{"kind": t.kind, "port": t.port, "gasLimit": t.fees.gas,
                                       "maxFeePerGas": t.fees.max_fee} for t in api.intents(data)]
            api.save_status()
            print(json.dumps(api.status))
            return 0
        worker = threading.Thread(target=api.worker, daemon=True)
        if signer:
            worker.start()
        deadline = time.monotonic()
        try:
            while not api.stopped.is_set():
                try:
                    api.observe(index)
                except (RpcError, OSError, ValueError) as exc:
                    api.status["observationError"] = revert_tag(exc)
                api.save_status()
                deadline += 15
                if deadline < time.monotonic():
                    deadline = time.monotonic()
                api.stopped.wait(max(0, deadline - time.monotonic()))
        finally:
            api.stopped.set()
            api.signal.set()
        return int("fatal" in api.status)
