"""Rebuild and compare the five dma runtimes on Robinhood Chain. Read-only."""
import argparse
from hashlib import sha256
import http.client
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tomllib
from urllib.parse import urlsplit

from eth_abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_utils import keccak
import rlp


SOLC = "0.8.30+commit.73712a01"
REMAP = ["forge-std/=../lib/forge-std/src/", "openzeppelin/=../lib/openzeppelin-contracts/contracts/"]
NAMES = dict(factory="PortFactory", portImpl="Port", registry="PortRegistry",
             lens="PortLens", executor="KeeperExecutor")
NETWORK = dict(chainId=4663, version=2, usdg="0x5fc5360d0400a0fd4f2af552add042d716f1d168",
               poolManager="0x8366a39cc670b4001a1121b8f6a443a643e40951",
               stateView="0xf3334192d15450cdd385c8b70e03f9a6bd9e673b",
               quoter="0x8dc178efb8111bb0973dd9d722ebeff267c98f94",
               multicall="0xca11bde05977b3631167028862be2a173976ca11")
CODE = {
    "usdg": "0x864cc9ad53b338b82da1f7cab85ab0b3d5c8861acb422b6fec63cf36234f36a6",
    "poolManager": "0xbd3881180b547f5fe817545743cfb4343e96b1bc6640dcd70c106b0066e95626",
    "quoter": "0xd707b1da8cb165e5ea35a3b4450d971eb562ec171e23492aa117036b78a868f6",
    "stateView": "0x7d9c591e0956fd89d98feb4ffcfe8bf1f7a62bd485edd979fa21d104b49878a6",
    "multicall": "0xd5c15df687b16f2ff992fc8d767b4216323184a2bbc6ee2f9c398c318e770891",
}
ZERO = "0x" + "00" * 20
READS = {"eth_chainId", "eth_getBlockByNumber", "eth_getTransactionReceipt", "eth_getCode", "eth_call"}


class Invalid(Exception):
    """Report only local reason codes, never a response body or an endpoint."""


def require(ok, reason):
    if not ok:
        raise Invalid(reason)


def parse(raw):
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "duplicate_field")
        return obj

    def invalid(_):
        raise Invalid("invalid_number")

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        raise Invalid("invalid_json") from None


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def hx(raw):
    return "0x" + raw.hex()


def digest(raw):
    return hx(keccak(raw))


def unhex(value):
    require(isinstance(value, str) and re.fullmatch("0x(?:[a-fA-F0-9]{2})*", value), "invalid_hex")
    return bytes.fromhex(value[2:])


def fixed(value, size):
    return (isinstance(value, str) and re.fullmatch(r"0x[a-f0-9]{%d}" % (size * 2), value)
            and value != hx(bytes(size)))


def quantity(s):
    require(isinstance(s, str) and re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})", s), "invalid_quantity")
    return int(s, 16)


def manifest(path, expected_id):
    d = parse(path.read_bytes())
    fields = {"deployer", "executorOwner", "startBlock", "startHash", "factoryTx", "runtimeKeccak",
              "latchThreshold", "deploymentId", "fork"} | set(NETWORK) | set(NAMES)
    require(isinstance(d, dict) and set(d) == fields, "manifest_fields")
    require(all(type(d[k]) is type(v) and d[k] == v for k, v in NETWORK.items()), "manifest_network")
    actual_id = hx(sha256(canonical({k: v for k, v in d.items() if k != "deploymentId"})).digest())
    require(actual_id == d["deploymentId"] == expected_id, "deployment_id")
    addresses = [d[k] for k in (*NAMES, "executorOwner", "deployer", *CODE)]
    require(all(fixed(v, 20) for v in addresses) and len(addresses) == len(set(addresses)), "manifest_address")
    require(hx(keccak(rlp.encode([unhex(d["factory"]), 1]))[-20:]) == d["portImpl"], "child_create")
    hashes = d["runtimeKeccak"]
    require(isinstance(hashes, dict) and hashes.keys() == NAMES.keys()
            and all(fixed(v, 32) for v in hashes.values()), "manifest_hashes")
    limit = d["latchThreshold"]
    require(isinstance(limit, str) and re.fullmatch("[1-9][0-9]{0,77}", limit)
            and int(limit) < 2**256, "manifest_threshold")
    require(type(d["startBlock"]) is int and 0 < d["startBlock"] < 2**53
            and fixed(d["startHash"], 32) and fixed(d["factoryTx"], 32), "manifest_start")
    f = d["fork"]
    require(f is None or (isinstance(f, dict) and set(f) == {"block", "hash"}
                          and type(f["block"]) is int and 0 < f["block"] < d["startBlock"]
                          and fixed(f["hash"], 32)), "manifest_origin")
    return d


def standard_input(root):
    profile = tomllib.loads((root / "foundry.toml").read_text(encoding="utf-8"))["profile"]["default"]
    build = dict(src="src", solc="0.8.30", evm_version="cancun", optimizer=True, optimizer_runs=200,
                 ast=True, auto_detect_remappings=False, remappings=REMAP)
    require(all(type(profile.get(k)) is type(v) and profile[k] == v for k, v in build.items())
            and set(profile) <= set(build) | {"libs", "test", "fs_permissions"}, "build_profile")
    settings = dict(evmVersion="cancun", viaIR=False, optimizer=dict(enabled=True, runs=200),
                    remappings=REMAP, metadata=dict(bytecodeHash="ipfs"),
                    outputSelection={"*": {"": ["ast"], "*": ["abi", "metadata", "evm.bytecode.object",
                                                               "evm.deployedBytecode"]}})
    sources = {}
    for path in sorted((root / "src").rglob("*.sol")):
        require(path.resolve() == path and path.is_file(), "source_path")
        sources[path.relative_to(root).as_posix()] = {"content": path.read_bytes().decode("utf-8")}
    return dict(language="Solidity", sources=sources, settings=settings)


def compile_sources(root, solc):
    inputs = standard_input(root)
    sources, settings = inputs["sources"], inputs["settings"]
    payload = canonical(inputs)
    try:
        proc = subprocess.run([solc, "--standard-json", "--no-import-callback"], input=payload,
                              capture_output=True, timeout=90, check=True)
    except (OSError, subprocess.SubprocessError):
        raise Invalid("compiler_unavailable") from None
    data = parse(proc.stdout)
    require(all(e.get("severity") != "error" for e in data.get("errors", [])), "compilation_failed")
    used = set()
    for name in NAMES.values():
        unit = f"src/{name}.sol"
        meta = parse(data["contracts"][unit][name]["metadata"])
        cfg = meta["settings"]
        require(meta["compiler"]["version"] == SOLC and cfg["compilationTarget"] == {unit: name}
                and cfg["evmVersion"] == settings["evmVersion"] and not cfg.get("viaIR", False)
                and cfg["optimizer"] == settings["optimizer"] and cfg["libraries"] == {}
                and cfg["metadata"] == settings["metadata"] and cfg["remappings"] == [":" + x for x in REMAP],
                "compiler_settings")
        for path, entry in meta["sources"].items():
            require(entry["keccak256"] == digest(sources[path]["content"].encode()), "source_digest")
            used.add(path)
    require(used == set(sources), "unexpected_sources")
    return data, {"solc": SOLC, "standardInputSha256": sha256(payload).hexdigest(),
                  "sources": {k: digest(v["content"].encode()) for k, v in sources.items()}}


def images(data, d):
    factory, asset, manager = d["factory"], d["usdg"], d["poolManager"]
    limit = int(d["latchThreshold"])
    # The implementation is created at nonce 1 in the factory constructor.
    layout = {
        "factory": ([asset, manager, ZERO, limit], dict(usdg=asset, poolManager=manager,
                                                        portImpl=d["portImpl"], latchThreshold=limit)),
        "portImpl": ([factory, asset, manager], dict(factory=factory, usdg=asset, poolManager=manager)),
        "registry": ([factory], dict(portFactory=factory)),
        "lens": ([factory], dict(factory=factory)),
        "executor": ([factory], dict(owner=d["executorOwner"], factory=factory, usdg=asset)),
    }
    out = {}
    for key, (args, values) in layout.items():
        name = NAMES[key]
        unit = f"src/{name}.sol"
        item = data["contracts"][unit][name]
        ctor, = [e for e in item["abi"] if e["type"] == "constructor"]
        init = bytes.fromhex(item["evm"]["bytecode"]["object"]) + encode([e["type"] for e in ctor["inputs"]], args)
        require(0 < len(init) <= 49152, "init_size")
        runtime = item["evm"]["deployedBytecode"]
        raw = bytearray.fromhex(runtime["object"])
        require(45 < len(raw) <= 24576 and not runtime["linkReferences"], "runtime_layout")
        contract, = [n for n in data["sources"][unit]["ast"]["nodes"]
                     if n["nodeType"] == "ContractDefinition" and n["name"] == name]
        ids = {str(n["id"]): n["name"] for n in contract["nodes"] if n.get("mutability") == "immutable"}
        refs = runtime["immutableReferences"]
        require(ids.keys() == refs.keys() and set(ids.values()) == values.keys(), "immutable_layout")
        for idx, locations in refs.items():
            value = values[ids[idx]]
            word = encode(["address" if isinstance(value, str) else "uint256"], [value])
            require(locations, "missing_reference")
            for loc in locations:
                offset = loc["start"]
                require(loc["length"] == 32 and 0 <= offset <= len(raw) - 32
                        and raw[offset:offset+32] == bytes(32), "immutable_reference")
                raw[offset:offset+32] = word
        out[key] = (bytes(raw), digest(init))
    return out


def ipv4(address, timeout, source_address=None):
    for family, kind, proto, _, endpoint in socket.getaddrinfo(*address, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(endpoint)
            return sock
        except OSError:
            sock.close()
    raise OSError("no_ipv4")


class Reader:
    def __init__(self, url, fork):
        u = urlsplit(url)
        local = u.scheme == "http" and u.hostname == "127.0.0.1" and u.port
        require(u.hostname and not u.fragment and u.username is None and u.password is None
                and (local or (not fork and u.scheme == "https")), "rpc_endpoint")
        self.target = (u.path or "/") + ("?" + u.query if u.query else "")
        self.connect = http.client.HTTPConnection if local else http.client.HTTPSConnection
        self.host, self.port, self.ident = u.hostname, u.port, 0

    def __call__(self, method, *params):
        require(method in READS, "unsupported_method")
        self.ident += 1
        body = json.dumps(dict(jsonrpc="2.0", id=self.ident, method=method, params=params)).encode()
        conn = self.connect(self.host, self.port, timeout=15)
        conn._create_connection = ipv4
        try:
            conn.request("POST", self.target, body, {"Content-Type": "application/json",
                                                    "User-Agent": "dma-runtime-verifier/2"})
            response = conn.getresponse()
            require(response.status != 429, "rpc_rate_limited")
            require(response.status == 200, "rpc_http")
            raw = response.read(4_194_305)
            require(len(raw) <= 4_194_304, "rpc_size")
        except (http.client.HTTPException, OSError, ValueError):
            raise Invalid("rpc_transport") from None
        finally:
            conn.close()
        obj = parse(raw)
        require(isinstance(obj, dict) and obj.get("jsonrpc") == "2.0"
                and type(obj.get("id")) is int and obj["id"] == self.ident, "rpc_envelope")
        require("error" not in obj, "rpc_error")
        require(obj.get("result") is not None, "rpc_missing")
        return obj["result"]


def header(read, number=None, block_hash=None):
    result = read("eth_getBlockByNumber", "latest" if number is None else hex(number), False)
    require(isinstance(result, dict) and fixed(result.get("hash"), 32), "block_header")
    height, observed = quantity(result.get("number")), result["hash"]
    require(0 < height < 2**53 and (number is None or height == number)
            and (block_hash is None or observed == block_hash), "canonical_block")
    return height, observed


def check_start(read, d):
    if d["fork"] is not None:
        header(read, d["fork"]["block"], d["fork"]["hash"])
    header(read, d["startBlock"], d["startHash"])
    receipt = read("eth_getTransactionReceipt", d["factoryTx"])
    require(isinstance(receipt, dict) and receipt.get("transactionHash") == d["factoryTx"]
            and receipt.get("blockHash") == d["startHash"] and quantity(receipt.get("blockNumber")) == d["startBlock"]
            and quantity(receipt.get("status")) == 1 and "to" in receipt and receipt["to"] is None
            and str(receipt.get("from")).lower() == d["deployer"]
            and str(receipt.get("contractAddress")).lower() == d["factory"], "factory_receipt")


def unpack(types, raw):
    try:
        values = decode(types, raw)
    except (DecodingError, ValueError, OverflowError):
        raise Invalid("invalid_abi") from None
    require(encode(types, values) == raw, "invalid_abi")
    return values


def links(read, d, tag, expect_token):
    checks = [
        ("factory", "portImpl", "portImpl"), ("factory", "poolManager", "poolManager"),
        ("factory", "usdg", "usdg"), ("portImpl", "factory", "factory"), ("portImpl", "usdg", "usdg"),
        ("portImpl", "poolManager", "poolManager"), ("registry", "portFactory", "factory"),
        ("lens", "factory", "factory"), ("executor", "factory", "factory"), ("executor", "owner", "executorOwner"),
        ("stateView", "poolManager", "poolManager"), ("quoter", "poolManager", "poolManager"),
        ("usdg", "decimals", None),
    ]
    calls = [(d[target], False, keccak(text=name + "()")[:4]) for target, name, _ in checks]
    calls.append((d["lens"], True, keccak(text="getFactoryState()")[:4]))
    data = keccak(text="aggregate3((address,bool,bytes)[])")[:4] + encode(["(address,bool,bytes)[]"], [calls])
    raw = unhex(read("eth_call", {"to": d["multicall"], "data": hx(data)}, tag))
    rows, = unpack(["(bool,bytes)[]"], raw)
    require(len(rows) == len(calls) and all(ok for ok, _ in rows), "missing_link")
    for (target, name, key), (_, row) in zip(checks, rows[:-1], strict=True):
        expected = encode(["address"], [d[key]]) if key else encode(["uint8"], [6])
        require(row == expected, "link_" + target + "_" + name)
    types = ["address", "address", "uint256", "address", "address", "address"]
    token, setter, limit, impl, asset, manager = unpack(types, rows[-1][1])
    require((impl, asset, manager) == (d["portImpl"], d["usdg"], d["poolManager"]), "factory_links")
    require(str(limit) == d["latchThreshold"], "factory_threshold")
    require((token == ZERO and setter == d["deployer"]) or
            (token not in (ZERO, asset) and setter == ZERO), "token_state")
    require(expect_token is None or token == expect_token, "unexpected_token")
    if token != ZERO:
        require(unhex(read("eth_getCode", token, tag)), "token_code")
    return dict(token=token, tokenSetter=setter, latchThreshold=str(limit), executorOwner=d["executorOwner"])


def verify(read, d, runtimes, report, block=None, block_hash=None, token=None):
    require(quantity(read("eth_chainId")) == NETWORK["chainId"], "chain_id")
    check_start(read, d)
    height, observed = header(read, block, block_hash)
    require(height >= d["startBlock"], "before_deployment")
    report.update(block=height, blockHash=observed, contracts=[], dependencies=[])
    tag = hex(height)
    failed = []
    for key, name in NAMES.items():
        expected, init_hash = runtimes[key]
        row = dict(name=name, address=d[key], block=height, initKeccak=init_hash,
                   expectedKeccak=digest(expected), manifestKeccak=d["runtimeKeccak"][key],
                   expectedLength=len(expected), observedKeccak=None, ok=False)
        report["contracts"].append(row)
        code = unhex(read("eth_getCode", d[key], tag))
        row.update(observedKeccak=digest(code), observedLength=len(code))
        if not code:
            row["error"] = "empty_code"
        elif code != expected:
            row["error"] = "runtime_mismatch"
            row["firstDifference"] = next((i for i, (a, b) in enumerate(zip(code, expected)) if a != b),
                                          min(len(code), len(expected)))
        elif row["manifestKeccak"] != row["expectedKeccak"]:
            row["error"] = "manifest_runtime"
        else:
            row["ok"] = True
        if not row["ok"]:
            failed.append(row["error"])
    if failed:
        raise Invalid(failed[0])
    for key, expected in CODE.items():
        code = unhex(read("eth_getCode", d[key], tag))
        report["dependencies"].append(dict(name=key, address=d[key], block=height,
                                           expectedKeccak=expected, observedKeccak=digest(code)))
        require(code and digest(code) == expected, "dependency_" + key)
    report["state"] = links(read, d, tag, token)
    check_start(read, d)
    header(read, height, observed)
    require(quantity(read("eth_chainId")) == NETWORK["chainId"], "chain_id")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", type=Path, required=True, help="Consumer deployment JSON")
    parser.add_argument("--deployment-id", required=True, help="Independently pinned 0x-prefixed deployment ID")
    parser.add_argument("--rpc", required=True, help="HTTPS endpoint or local http://127.0.0.1:PORT")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Directory holding foundry.toml and src/")
    parser.add_argument("--solc", default="solc", help="Path to Solidity " + SOLC)
    parser.add_argument("--block", type=int, help="Pin a decimal height together with --block-hash")
    parser.add_argument("--block-hash", help="Hash at --block (otherwise read the latest block and pin it)")
    parser.add_argument("--token", help="Require a specific token address, or zero before linking")
    args = parser.parse_args()
    report = {"ok": False}
    try:
        require((args.block is None and args.block_hash is None) or
                (args.block is not None and 0 < args.block < 2**53 and fixed(args.block_hash, 32)), "block_pin")
        token = args.token.lower() if args.token else args.token
        require(token in (None, ZERO) or fixed(token, 20), "token_pin")
        d = manifest(args.deployment, args.deployment_id)
        report.update({k: d[k] for k in ("chainId", "deploymentId", "fork", "startBlock", "startHash", "factoryTx")})
        read = Reader(args.rpc, d["fork"] is not None)
        compiled, report["build"] = compile_sources(args.root.resolve(), args.solc)
        verify(read, d, images(compiled, d), report, args.block, args.block_hash, token)
        report["ok"] = True
    except Invalid as exc:
        report["error"] = str(exc)
    except (OSError, KeyError, ValueError, TypeError, IndexError, OverflowError, UnicodeError):
        report["error"] = "invalid_input"
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
