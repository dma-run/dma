"""ABI and deterministic deployment helpers."""
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import gettempdir

PROJECT = Path(__file__).resolve().parents[1]
OUT = PROJECT / "out"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def cast(*args, env=None, data=None):
    child = subprocess.run(["cast", *map(str, args)], input=data, capture_output=True, env=env, cwd=gettempdir())
    require(child.returncode == 0, f"cast {args[0]} failed with status {child.returncode}")
    return child.stdout.decode().strip()


def artifact(name):
    return json.loads((OUT / f"{name}.sol" / f"{name}.json").read_text())


def creation(name, signature, args):
    return artifact(name)["bytecode"]["object"] + cast("abi-encode", signature, *args)[2:]


def create(sender, nonce):
    return cast("compute-address", sender, "--nonce", nonce).split()[-1].lower()


def transaction(sender, data="0x", to=None, value=0):
    tx = {"from":sender, "data":data, "value":hex(value)}
    if to:
        tx["to"] = to
    return tx


def digest(code):
    return hashlib.sha256(bytes.fromhex(code[2:])).hexdigest()


def template_runtime(name, values, built=None):
    if built is None:
        built = artifact(name)
    template = bytearray.fromhex(built["deployedBytecode"]["object"][2:])
    declarations = built["ast"]["nodes"]
    contract = next(node for node in declarations if node.get("name") == name)
    names = {str(node["id"]): node["name"] for node in contract["nodes"]
             if node.get("mutability") == "immutable"}
    references = built["deployedBytecode"].get("immutableReferences", {})
    require(set(references) == set(names) and set(names.values()) == set(values),
            f"{name}: immutable values do not match compiler references")
    for item, offsets in references.items():
        value = values[names[item]]
        if isinstance(value, str):
            value = int(value, 16)
        for ref in offsets:
            start, size = ref["start"], ref["length"]
            require(size == 32 and template[start:start + size] == bytes(size),
                    f"{name}: invalid immutable offset")
            template[start:start + size] = value.to_bytes(size, "big")
    return "0x" + template.hex()
