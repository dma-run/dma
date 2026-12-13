"""Plan, deploy, resume, replace a pending deployment, and verify deployed code."""
import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from budget import CAP, Budget, budget, cancellation_budget, cancellation_price, estimate_gas, price
from evm import artifact, cast, create, creation, digest, require, template_runtime, transaction
from rpc import CHAIN_ID, PUBLIC_RPC, Rpc, RpcError, is_loopback, utc, write_json
from submission import NOT_BROADCAST, Submission, data_fingerprint
from wallets import sign

CONFIG = Path(__file__).with_name("config.json")
ZERO = "0x" + "0" * 40
NAMES = ("PortFactory", "PortRegistry", "PortLens")
CONSTRUCTORS = {
    "PortFactory": "f(address,address,address,uint256)",
    "PortRegistry": "f(address)",
    "PortLens": "f(address)",
}


def load(path):
    return json.loads(path.read_text())


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def address(value):
    require(isinstance(value, str) and re.fullmatch(r"0x[0-9a-fA-F]{40}", value), "invalid account address")
    require(int(value, 16) != 0, "zero account address")
    return value.lower()


def get_nonce(rpc, sender, tag="latest"):
    return rpc.number("eth_getTransactionCount", sender, tag)


def check_anvil(rpc):
    require(is_loopback(rpc.url), "writes require Anvil on loopback")
    require(rpc.number("eth_chainId") == CHAIN_ID, "unexpected chain")
    version = rpc.call("web3_clientVersion")
    require(isinstance(version, str) and "anvil" in version.lower(), "writes require Anvil on loopback")
    try:
        info = rpc.call("anvil_nodeInfo")
    except RpcError:
        info = None
    require(isinstance(info, dict) and bool(info), "writes require Anvil node information")


def deployed_code(rpc, account):
    code = rpc.call("eth_getCode", account, "latest")
    require(isinstance(code, str) and re.fullmatch(r"0x(?:[a-fA-F0-9]{2})*", code), "invalid code reply")
    return code.lower()


def construction(name, args):
    return creation(name, CONSTRUCTORS[name], args)


def expected_code(plan):
    factory, _, _ = plan["stages"]
    usdc, pool, _, threshold = factory["args"]
    implementation = plan["implementation"]["address"]
    return {
        "PortFactory": template_runtime("PortFactory", {
            "usdc": usdc, "poolManager": pool, "portImpl": implementation, "latchThreshold": threshold,
        }),
        "Port": template_runtime("Port", {"factory": factory["address"], "usdc": usdc, "poolManager": pool}),
        "PortRegistry": template_runtime("PortRegistry", {"portFactory": factory["address"]}),
        "PortLens": template_runtime("PortLens", {"factory": factory["address"]}),
    }


def build_settings(names):
    return {
        name: {
            "compiler": artifact(name)["metadata"]["compiler"]["version"],
            "evmVersion": artifact(name)["metadata"]["settings"]["evmVersion"],
            "optimizer": artifact(name)["metadata"]["settings"]["optimizer"],
        }
        for name in names
    }


@contextmanager
def write_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("manifest is in use") from None
        yield


class Deployment:
    def __init__(self, args):
        self.args = args
        self.sender = address(args.deployer)
        self.manifest_path = args.manifest
        self.journal_path = self.manifest_path.with_suffix(".journal.json")
        self.local = is_loopback(args.rpc)
        self.writes = args.command in ("execute", "cancel")
        self.signed = not self.local or bool(args.keystore or args.password_file)
        self.approved_hash = file_hash(self.manifest_path) if self.writes else None
        if not self.local and self.writes:
            self.guard()
            require(is_loopback(args.relay), "broadcast relay must be on loopback")
            self.rpc = Rpc(args.relay.rstrip("/") + f"/{CHAIN_ID}")
            identity = self.rpc.call("relayIdentity")
            require(identity["upstreamHash"] == sha256(args.rpc.encode()).hexdigest()
                    and identity["sendEnabled"], "broadcast relay mismatch")
        else:
            self.rpc = Rpc(args.rpc)
        if self.local and self.writes:
            check_anvil(self.rpc)
        else:
            require(self.rpc.number("eth_chainId") == CHAIN_ID, "unexpected chain")
        if self.writes and self.signed:
            require(args.keystore and args.password_file, "keystore and password file required")
        self.journal = {}

    def guard(self):
        if not self.local:
            require(self.args.authorize and self.args.keystore and self.args.password_file,
                    "authorization, keystore and password file required")
            require(os.environ.get("DEPLOY_MANIFEST_SHA256") == self.approved_hash == file_hash(self.manifest_path),
                    "approved manifest hash mismatch")

    def plan(self):
        require(not self.manifest_path.exists(), "choose a new path for the manifest")
        require(deployed_code(self.rpc, self.sender) == "0x", "sender must have no code")
        nonce = get_nonce(self.rpc, self.sender)
        require(nonce == get_nonce(self.rpc, self.sender, "pending"), "sender has a pending nonce")
        config = load(self.args.config)
        usdc, pool = address(config["usdc"]), address(config["poolManager"])
        require(config["token"].lower() == ZERO, "initial token must be zero")
        threshold = config["latchThreshold"]
        require(type(threshold) is int and 0 <= threshold < 2**256, "invalid latch threshold")
        factory = create(self.sender, nonce)
        arguments = ([usdc, pool, ZERO, threshold], [factory], [factory])
        base_fee, gas_price, max_fee = price(self.rpc)
        replacement = cancellation_price(max_fee, max_fee)
        history = self.rpc.call("eth_feeHistory", "0x1", "latest", [])
        require(isinstance(history, dict), "invalid fee history reply")
        plan = {
            "chainId": CHAIN_ID,
            "created": utc(),
            "from": self.sender,
            "nonce": nonce,
            "price": {
                "baseFeePerGas": base_fee,
                "gasPrice": gas_price,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": 0,
                "replacementFeePerGas": replacement,
                "cap": CAP,
                "feeHistory": history,
            },
            "implementation": {"name": "Port", "address": create(factory, 1), "args": [factory, usdc, pool]},
            "stages": [
                {"name": name, "nonce": nonce + index, "address": create(self.sender, nonce + index), "args": args}
                for index, (name, args) in enumerate(zip(NAMES, arguments, strict=True))
            ],
        }
        runtime = expected_code(plan)
        funding = 0
        for row in plan["stages"]:
            name = row["name"]
            initcode = construction(name, row["args"])
            override = {self.sender: {"balance": hex(10**20), "nonce": hex(row["nonce"])}}
            gas = estimate_gas(self.rpc, transaction(self.sender, initcode), max_fee, override)
            fees = budget(max_fee, gas)
            row.update(initSha256=digest(initcode), runtimeSha256=digest(runtime[name]), estimate=gas,
                       gasLimit=fees.gas, maxFeePerGas=max_fee)
            funding += fees.upfront
        plan["requiredBalance"] = funding
        plan["implementation"].update(
            initSha256=digest(creation("Port", "f(address,address,address)", plan["implementation"]["args"])),
            runtimeSha256=digest(runtime["Port"]),
        )
        plan["build"] = build_settings((*NAMES, "Port"))
        write_json(self.manifest_path, plan)
        return plan

    def _plan(self):
        plan = load(self.manifest_path)
        require(plan["from"] == self.sender and plan["chainId"] == CHAIN_ID, "manifest identity mismatch")
        require(tuple(row["name"] for row in plan["stages"]) == NAMES, "invalid deployment order")
        n = plan["nonce"]
        factory = plan["stages"][0]["address"]
        for index, stage in enumerate(plan["stages"]):
            require(stage["nonce"] == n + index and create(self.sender, n + index) == stage["address"],
                    "manifest CREATE address mismatch")
        usdc, pool, token, _ = plan["stages"][0]["args"]
        require(token == ZERO and all(s["args"] == [factory] for s in plan["stages"][1:]), "invalid constructor binding")
        require(plan["implementation"]["address"] == create(factory, 1)
                and plan["implementation"]["args"] == [factory, usdc, pool], "implementation address mismatch")
        code = expected_code(plan)
        for stage in [*plan["stages"], plan["implementation"]]:
            require(digest(code[stage["name"]]) == stage["runtimeSha256"], "manifest runtime mismatch")
        return plan

    def _load_journal(self):
        manifest_hash = file_hash(self.manifest_path)
        self.journal = load(self.journal_path) if self.journal_path.exists() else {
            "manifestSha256": manifest_hash, "transactions": [],
        }
        require(self.journal["manifestSha256"] == manifest_hash, "journal manifest mismatch")
        require(not self.journal.get("needsNewManifest"), "nonce was consumed; create and review a new manifest")

    def save(self):
        write_json(self.journal_path, self.journal, durable=True)

    def send(self, stage, tx, fees, kind, prior=None, replaces=None):
        rpc = self.rpc
        tx = dict(tx, **fees.params(), nonce=hex(stage["nonce"]))
        if prior is not None:
            row = prior
        else:
            row = {
                "label": stage["name"], "chain": CHAIN_ID, "nonce": stage["nonce"], "sender": self.sender,
                "target": tx.get("to"), "value": fees.value, "gasLimit": fees.gas, "maxFeePerGas": fees.max_fee,
                "kind": kind, "submission": "submitting", "dataHash": data_fingerprint(tx["data"]),
            }
            if replaces is not None:
                row["replaces"] = replaces
            if self.signed:
                self.guard()
                signed = sign(CHAIN_ID, tx, stage["nonce"], fees, self.args.keystore, self.args.password_file)
                row["raw"] = signed
                row["hash"] = cast("keccak", data=signed.encode())
            else:
                check_anvil(rpc)
                rpc.call("anvil_impersonateAccount", self.sender)
                row.update(forkStartBlock=rpc.number("eth_blockNumber"), forkDataHash=row["dataHash"])
            self.journal["transactions"].append(row)
            self.save()

        require(row["nonce"] == stage["nonce"] and row["sender"] == self.sender
                and row["dataHash"] == data_fingerprint(tx["data"]) and row["kind"] == kind
                and row.get("replaces") == replaces, "journal transaction differs")
        if "raw" in row:
            require(cast("keccak", data=row["raw"].encode()) == row["hash"], "journal raw hash mismatch")
            method, payload = "eth_sendRawTransaction", row["raw"]
        else:
            require(self.local and not self.signed, "impersonated transaction requires local mode")
            method, payload = "eth_sendTransaction", tx

        resolution = Submission(rpc, row, self.save)

        def submit(_):
            self.guard()
            if self.local:
                check_anvil(rpc)
            if kind == "deploy":
                require(deployed_code(rpc, stage["address"]) == "0x", "planned address already has code")
            require(resolution.reusable_nonce(resolution.nonces()), "nonce changed before submission")
            return rpc.call(method, payload)

        receipt = resolution.send(submit)
        self.record(row, receipt)
        return receipt

    def record(self, row, receipt):
        row.update(submission="mined", status=int(receipt["status"], 16), receipt=receipt)
        self.save()

    def _bind(self, plan, stage, receipt):
        require(receipt["status"] == "0x1" and (receipt.get("contractAddress") or "").lower() == stage["address"],
                "deployment receipt does not match planned address")
        code = expected_code(plan)
        require(deployed_code(self.rpc, stage["address"]) == code[stage["name"]], "deployed runtime mismatch")
        if stage["name"] == "PortFactory":
            require(deployed_code(self.rpc, plan["implementation"]["address"]) == code["Port"],
                    "implementation runtime mismatch")

    def execute(self):
        plan = self._plan()
        self._load_journal()
        rpc = self.rpc
        for stage in plan["stages"]:
            rows = [r for r in self.journal["transactions"] if r["label"] == stage["name"]]
            self._resolve_replacement(plan, stage, rows)
            row = next((r for r in reversed(rows) if r["kind"] == "deploy"), None)
            if row is not None:
                receipt = Submission(rpc, row, self.save).reconcile()
                if receipt is not None:
                    self._bind(plan, stage, receipt)
                    self.record(row, receipt)
                    if self.args.stop_after == stage["name"]:
                        raise RuntimeError(f"stopped after {stage['name']}")
                    continue
            require(deployed_code(rpc, self.sender) == "0x", "sender code changed")
            require(get_nonce(rpc, self.sender) == get_nonce(rpc, self.sender, "pending") == stage["nonce"],
                    "deployment nonce changed; create a new manifest")
            require(deployed_code(rpc, stage["address"]) == "0x", "planned address already has code")
            initcode = construction(stage["name"], stage["args"])
            require(digest(initcode) == stage["initSha256"], "creation bytecode differs from manifest")
            tx = transaction(self.sender, initcode)
            if row is not None:
                fees = Budget(row["maxFeePerGas"], row["gasLimit"], row["value"])
            else:
                _, _, max_fee = price(rpc)
                cancellation_price(max_fee, max_fee)
                fees = budget(max_fee, estimate_gas(rpc, tx, max_fee))
            require(fees.gas <= stage["gasLimit"], "deployment gas exceeds the manifest gas limit")
            require(rpc.number("eth_getBalance", self.sender, "latest") >= fees.upfront,
                    "sender cannot cover deployment")
            receipt = self.send(stage, tx, fees, "deploy", row)
            self._bind(plan, stage, receipt)
            if self.args.stop_after == stage["name"]:
                raise RuntimeError(f"stopped after {stage['name']}")
        return self.verify()

    def _resolve_replacement(self, plan, stage, rows):
        if len(rows) < 2 or rows[-1]["kind"] != "cancel":
            return
        original, cancellation = rows[-2:]
        receipt, _ = Submission(self.rpc, cancellation, self.save).probe()
        if receipt is not None:
            self.record(cancellation, receipt)
            self._finish_replacement(stage, original, receipt)
        receipt, _ = Submission(self.rpc, original, self.save).probe()
        require(receipt is not None, "replacement remains unresolved; use cancel to resume it")
        self._bind(plan, stage, receipt)
        self.record(original, receipt)

    def cancel(self):
        plan = self._plan()
        self._load_journal()
        rows = self.journal["transactions"]
        require(rows, "no unresolved deployment")
        previous = rows[-1] if rows[-1]["kind"] == "cancel" else None
        row = rows[-2] if previous is not None else rows[-1]
        require(row["kind"] == "deploy" and row.get("submission") not in ("mined", NOT_BROADCAST),
                "no unresolved deployment")
        stage = next(s for s in plan["stages"] if s["name"] == row["label"])
        rpc = self.rpc

        if previous is not None:
            receipt = Submission(rpc, previous, self.save).reconcile()
            if receipt is not None:
                self.record(previous, receipt)
                self._finish_replacement(stage, row, receipt)

        resolution = Submission(rpc, row, self.save)
        receipt, visible = resolution.probe()
        require(receipt is None and visible, "expected pending deployment")
        tx = rpc.call("eth_getTransactionByHash", row["hash"])
        require(tx["blockNumber"] is None and int(tx["nonce"], 16) == row["nonce"]
                and tx["from"].lower() == self.sender, "pending transaction mismatch")
        require(get_nonce(rpc, self.sender) == row["nonce"], "nonce has already been consumed")
        original_fee = int(tx["maxFeePerGas"], 16)
        require(original_fee == row["maxFeePerGas"], "pending fee does not match journal")
        payment = transaction(self.sender, to=self.sender)
        if previous is None:
            _, _, market_fee = price(rpc)
            fees = cancellation_budget(original_fee, market_fee, lambda fee: estimate_gas(rpc, payment, fee))
        else:
            fees = Budget(previous["maxFeePerGas"], previous["gasLimit"], 0)
        receipt = self.send(stage, payment, fees, "cancel", previous, row["hash"])
        self._finish_replacement(stage, row, receipt)

    def _finish_replacement(self, stage, original, receipt):
        require(receipt["status"] == "0x1" and not receipt.get("contractAddress"), "replacement failed")
        require(self.rpc.call("eth_getTransactionReceipt", original["hash"]) is None
                and deployed_code(self.rpc, stage["address"]) == "0x"
                and get_nonce(self.rpc, self.sender) == original["nonce"] + 1,
                "replacement did not clear the planned address")
        self.journal["needsNewManifest"] = True
        self.save()
        raise RuntimeError("pending deployment replaced; create and review a new manifest")

    def verify(self):
        plan = self._plan()
        self._load_journal()
        factory, registry, lens = plan["stages"]
        usdc, pool, _, threshold = factory["args"]
        implementation = plan["implementation"]["address"]
        accounts = {
            "PortFactory": factory["address"], "PortRegistry": registry["address"], "PortLens": lens["address"],
            "Port": implementation,
        }
        expected = {
            "PortFactory": {
                "usdc()": (usdc,), "poolManager()": (pool,), "portImpl()": (implementation,),
                "token()": (ZERO,), "tokenSetter()": (self.sender,), "latchThreshold()": (threshold,),
            },
            "PortRegistry": {"portFactory()": (factory["address"],)},
            "PortLens": {"getFactoryState()": (ZERO, self.sender, threshold, implementation, usdc, pool)},
            "Port": {"factory()": (factory["address"],), "usdc()": (usdc,), "poolManager()": (pool,)},
        }
        code = expected_code(plan)
        for name, account in accounts.items():
            require(deployed_code(self.rpc, account) == code[name], f"{name}: code differs")
            for signature, values in expected[name].items():
                actual = self.rpc.call("eth_call", {"to": account, "data": cast("sig", signature)}, "latest")
                words = [int(value, 16) if isinstance(value, str) else value for value in values]
                require(actual == "0x" + "".join(format(word, "064x") for word in words), f"{name}: {signature} differs")
        transactions = {}
        for stage in plan["stages"]:
            row = next((r for r in self.journal["transactions"] if r["label"] == stage["name"]
                        and r["kind"] == "deploy" and r.get("status") == 1), None)
            require(row is not None, "deployment receipt missing from journal")
            receipt = self.rpc.call("eth_getTransactionReceipt", row["hash"])
            require(receipt is not None and receipt["transactionHash"].lower() == row["hash"], "receipt mismatch")
            self._bind(plan, stage, receipt)
            transactions[stage["name"]] = {
                "hash": row["hash"], "block": int(receipt["blockNumber"], 16), "gasUsed": int(receipt["gasUsed"], 16),
            }
        result = {
            "chainId": CHAIN_ID, "deployer": self.sender, "addresses": accounts,
            "block": max(tx["block"] for tx in transactions.values()), "transactions": transactions,
            "constructorArgs": {s["name"]: s["args"] for s in [*plan["stages"], plan["implementation"]]},
            "runtimeSha256": {name: digest(runtime) for name, runtime in code.items()},
            "build": plan["build"], "manifestSha256": file_hash(self.manifest_path), "passed": True,
        }
        if self.args.output is not None:
            write_json(self.args.output, result)
        return result


def options():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "execute", "cancel", "verify"))
    parser.add_argument("--rpc", default=PUBLIC_RPC)
    parser.add_argument("--relay", default="http://127.0.0.1:18770")
    parser.add_argument("--deployer", required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--authorize", action="store_true")
    parser.add_argument("--keystore", type=Path)
    parser.add_argument("--password-file", type=Path)
    parser.add_argument("--stop-after", choices=NAMES)
    return parser.parse_args()


def main():
    args = options()
    try:
        job = Deployment(args)
        require(not args.stop_after or job.local and args.command == "execute", "step stops require local execute")
        if job.writes or args.command == "plan":
            with write_lock(job.manifest_path.with_suffix(".lock")):
                result = getattr(job, args.command)()
        else:
            result = getattr(job, args.command)()
        print(json.dumps({**result, "manifestSha256": file_hash(job.manifest_path)}, indent=2))
    except (RuntimeError, ValueError, OSError, TypeError, KeyError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
