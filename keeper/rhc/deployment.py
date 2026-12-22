"""Extract a consumer manifest from a verified deployment and verify its live links."""
import argparse
from hashlib import sha256
from pathlib import Path

from eth_utils import keccak

from .order import USDG, ZERO, address, port_of, spec_call, uint
from .pools import MANAGER, QUOTER, STATE
from .rpc import CHAIN, MULTI, PUBLIC, Rpc, calldata, hx, quantity, require, result, unhex
from .storage import atomic, encode_json, read_json

PROTOCOL = dict(version=2, chainId=CHAIN, usdg=USDG, poolManager=MANAGER, stateView=STATE,
                quoter=QUOTER, multicall=MULTI)
HASHES = {
    USDG: "0x864cc9ad53b338b82da1f7cab85ab0b3d5c8861acb422b6fec63cf36234f36a6",
    MANAGER: "0xbd3881180b547f5fe817545743cfb4343e96b1bc6640dcd70c106b0066e95626",
    QUOTER: "0xd707b1da8cb165e5ea35a3b4450d971eb562ec171e23492aa117036b78a868f6",
    STATE: "0x7d9c591e0956fd89d98feb4ffcfe8bf1f7a62bd485edd979fa21d104b49878a6",
    MULTI: "0xd5c15df687b16f2ff992fc8d767b4216323184a2bbc6ee2f9c398c318e770891",
}
NAMES = dict(factory="PortFactory", portImpl="Port", registry="PortRegistry",
             lens="PortLens", executor="KeeperExecutor")
IDENTITY = set(PROTOCOL) | set(NAMES) | {
    "startBlock", "startHash", "factoryTx", "runtimeKeccak", "executorOwner",
    "deployer", "latchThreshold", "fork",
}


def fingerprint(data):
    return hx(sha256(encode_json(data)).digest())


def from_verified(verified):
    plan, journal = verified["plan"], verified["journal"]
    require(plan["format"] == "rhc-create-v2" and not plan["dry"] and
            journal["planSha256"] == fingerprint(plan)[2:], "unverified_plan")
    cfg = plan["config"]
    require(cfg["chainId"] == CHAIN and cfg["usdg"] == USDG and cfg["poolManager"] == MANAGER
            and cfg["token"] == ZERO and cfg["mode"] == "rehearsal" and plan["fork"], "wrong_network")
    contracts = plan["contracts"]
    stages = journal["stages"]
    require([s["name"] for s in stages] == [n for n in NAMES.values() if n != "Port"], "missing_stage")
    images = {}
    for stage in stages:
        r = stage["receipt"]
        expected = contracts[stage["name"]]
        require(r and r["contract"] == expected["address"] and r["sender"] == expected["sender"]
                and r["hash"] in {a["tx"]["hash"] for a in stage["attempts"]}, "missing_receipt")
        images.update(r["runtimeKeccak"])
    require(images == {name: contracts[name]["runtimeKeccak"] for name in NAMES.values()}, "wrong_code")
    factory = stages[0]["receipt"]
    manifest = dict(**PROTOCOL, **{k: contracts[n]["address"] for k, n in NAMES.items()},
                    runtimeKeccak={k: images[n] for k, n in NAMES.items()},
                    executorOwner=plan["keeper"], deployer=plan["deployer"],
                    startBlock=factory["block"], startHash=factory["blockHash"], factoryTx=factory["hash"],
                    latchThreshold=str(cfg["latchThreshold"]), fork=plan["fork"])
    return {**manifest, "deploymentId": fingerprint(manifest)}


class Deployment:
    def __init__(self, data):
        require(isinstance(data, dict) and set(data) == IDENTITY | {"deploymentId"} and
                all(data[k] == v for k, v in PROTOCOL.items()) and type(data["chainId"]) is int and
                type(data["version"]) is int, "wrong_deployment")
        require(data["deploymentId"] == fingerprint({k: data[k] for k in IDENTITY}), "wrong_deployment")
        values = [data[k] for k in (*NAMES, "executorOwner", "deployer")]
        require(len(set(values)) == len(values) and all(v == address(v) and v not in HASHES for v in values),
                "invalid_deployment_address")
        require(set(data["runtimeKeccak"]) == set(NAMES) and
                all(unhex(v, 32) for v in data["runtimeKeccak"].values()), "invalid_code_hash")
        require(type(data["startBlock"]) is int and 0 < data["startBlock"] < 2**53 and
                isinstance(data["latchThreshold"], str) and uint(data["latchThreshold"], 256) > 0,
                "invalid_deployment")
        unhex(data["startHash"], 32)
        unhex(data["factoryTx"], 32)
        origin = data["fork"]
        if origin is not None:
            require(set(origin) == {"block", "hash"} and type(origin["block"]) is int and
                    0 < origin["block"] < data["startBlock"], "invalid_origin")
            unhex(origin["hash"], 32)
        self.data = data
        self.id = data["deploymentId"]
        self.factory, self.impl, self.registry, self.lens, self.executor = (data[k] for k in NAMES)
        self.owner = data["executorOwner"]
        self.start = data["startBlock"]

    @classmethod
    def load(cls, path):
        return cls(read_json(path))

    def predict(self, rpc, spec, block):
        local = port_of(self.factory, self.impl, spec)
        port, salt = rpc.view(self.factory, spec_call("predictPort", spec), ["address", "bytes32"], block)
        require(port == local["port"] and hx(salt) == local["salt"], "predict_mismatch")
        return port

    def links(self, rpc, tag):
        expected = [
            (self.factory, "portImpl()", self.impl), (self.factory, "poolManager()", MANAGER),
            (self.factory, "usdg()", USDG), (self.impl, "factory()", self.factory),
            (self.impl, "usdg()", USDG), (self.impl, "poolManager()", MANAGER),
            (self.registry, "portFactory()", self.factory), (self.lens, "factory()", self.factory),
            (self.executor, "factory()", self.factory), (self.executor, "owner()", self.owner),
            (STATE, "poolManager()", MANAGER), (QUOTER, "poolManager()", MANAGER),
        ]
        calls = [(target, calldata(sig)) for target, sig, _ in expected]
        rows = rpc.multi(calls + [(USDG, calldata("decimals()")), (self.lens, calldata("getFactoryState()"))],
                         tag, "deployment")
        require(all(rows), "missing_link")
        for (_, _, want), raw in zip(expected, rows[:-2], strict=True):
            require(result(["address"], raw) == (want,), "wrong_link")
        require(result(["uint8"], rows[-2]) == (6,), "wrong_decimals")
        token, setter, threshold, impl, usdg, manager = result(
            ["address", "address", "uint256", "address", "address", "address"], rows[-1])
        require((impl, usdg, manager, str(threshold)) == (self.impl, USDG, MANAGER, self.data["latchThreshold"])
                and ((token == ZERO and setter == self.data["deployer"]) or
                     (token not in (ZERO, USDG) and setter == ZERO)), "wrong_factory")
        return dict(token=token, tokenSetter=setter, latchThreshold=str(threshold))

    def verify(self, rpc, *, send=False):
        rpc.armed = False
        origin = self.data["fork"]
        if send and origin is None:
            require(rpc.url == PUBLIC and not rpc.local, "official_rpc_required")
        require(rpc.number("eth_chainId") == CHAIN, "wrong_chain_or_version")
        if origin is not None:
            require(rpc.local, "fork_required")
            rpc.canonical(origin)
        head = rpc.header()
        expected = {**HASHES, **{self.data[k]: value for k, value in self.data["runtimeKeccak"].items()}}
        tag = hex(head["block"])
        for addr, digest in expected.items():
            code = unhex(rpc.call("eth_getCode", addr, tag))
            require(code and hx(keccak(code)) == digest, "wrong_code")
        h = rpc.header(self.start)
        receipt = rpc.call("eth_getTransactionReceipt", self.data["factoryTx"])
        require(receipt and receipt["transactionHash"] == self.data["factoryTx"] and
                h["hash"] == self.data["startHash"] == receipt["blockHash"] and
                receipt["contractAddress"].lower() == self.factory and receipt["from"].lower() == self.data["deployer"]
                and quantity(receipt["blockNumber"]) == self.start and quantity(receipt["status"]) == 1,
                "wrong_start")
        state = self.links(rpc, tag)
        rpc.canonical(head)
        if send:
            if origin is None:
                rpc.armed = True
            else:
                rpc.arm(origin)
        return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verified", type=Path, required=True)
    parser.add_argument("--rpc", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    deployment = Deployment(from_verified(read_json(args.verified)))
    rpc = Rpc(args.rpc)
    deployment.verify(rpc)
    atomic(args.out, deployment.data, verify=Deployment)
    print(deployment.id)


if __name__ == "__main__":
    main()
