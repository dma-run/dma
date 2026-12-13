"""Check planning, deployment, restart, transaction replacement and offline signing."""
import argparse
from contextlib import contextmanager, suppress
from hashlib import pbkdf2_hmac, scrypt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import Request

from budget import Budget, CAP, cancellation_price, price
from deploy import NAMES, check_anvil, construction, file_hash
from evm import PROJECT, cast, creation, digest, require, transaction
from rpc import CHAIN_ID, LOOPBACK, PUBLIC_RPC, Rpc, RpcError, utc, write_json
from wallets import make_wallet, sign, wallet_address

SCRIPTS = Path(__file__).resolve().parent
SENDER = "0x" + "2859c10f".zfill(40)
TARGETS = (
    "0x05176c5205ab085e063de83ab8537377e7113fe1",
    "0xf70da97812cb96acdf810712aa562db8dfa3dbef",
    "0xe2e105d3f7209a9da11f83ccf3e7398a753823f1",
)


def wait_until(check, message, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(.025)
    raise RuntimeError(message)


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


@contextmanager
def process(command, log, *, env=None, ready=None):
    with log.open("wb") as out:
        proc = subprocess.Popen(command, stdout=out, stderr=subprocess.STDOUT, env=env, cwd=PROJECT)
        try:
            if ready is not None:
                def alive():
                    require(proc.poll() is None, f"{command[0]} exited during startup; see {log}")
                    try:
                        return ready()
                    except (RpcError, OSError):
                        return False
                wait_until(alive, f"{command[0]} did not start")
            yield proc
        finally:
            stop(proc)


def invocation(rpc, mode, manifest, deployer=SENDER, *options):
    return [sys.executable, str(SCRIPTS / "deploy.py"), mode, "--rpc", rpc.url, "--deployer", deployer,
            "--manifest", str(manifest), *map(str, options)]


def invoke(rpc, mode, manifest, label, deployer=SENDER, *options, status=0, rest=None):
    argv = invocation(rpc, mode, manifest, deployer, *options)
    with (manifest.parent / f"{label}.log").open("wb") as out:
        child = subprocess.run(argv, stdout=out, stderr=subprocess.STDOUT)
    result = (manifest.parent / f"{label}.log").read_text()
    require(child.returncode == status and (rest is None or rest in result),
            f"{label} exited {child.returncode}; see {manifest.parent}")
    return json.loads(result) if status == 0 else None


class SendProxy:
    def __init__(self, backend, port):
        self.backend = backend
        self.mode = None
        self.requests = []
        self.lookups = []
        self.cut = threading.Event()
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                request = json.loads(body)
                mode = None
                if isinstance(request, dict) and request["method"] == "eth_sendRawTransaction":
                    with owner.lock:
                        owner.requests.append(request["params"][0])
                        mode, owner.mode = owner.mode, None
                    if mode == "before":
                        owner.cut.set()
                        self.close_connection = True
                        return
                try:
                    upstream = Request(owner.backend.url, body, {"Content-Type": "application/json"})
                    with LOOPBACK.open(upstream, timeout=30) as reply:
                        result = reply.read()
                except OSError:
                    self.send_error(502)
                    return
                if mode == "after":
                    owner.cut.set()
                    self.close_connection = True
                    return
                if isinstance(request, dict) and request["method"] == "eth_getTransactionByHash":
                    with owner.lock:
                        owner.lookups.append((request["params"][0], json.loads(result).get("result") is not None))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(result)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.rpc = Rpc(f"http://127.0.0.1:{port}")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def arm(self, mode):
        self.cut.clear()
        with self.lock:
            self.mode = mode
            self.requests.clear()
            self.lookups.clear()


def journal_rows(manifest):
    path = manifest.with_suffix(".journal.json")
    return json.loads(path.read_text())["transactions"] if path.exists() else []


def nonce(rpc, address):
    return rpc.number("eth_getTransactionCount", address, "latest")


def pending(rpc, manifest, child, kind):
    def lookup():
        require(child.poll() is None, f"{kind} sender exited before transaction became pending")
        matching = [r for r in journal_rows(manifest) if r["kind"] == kind and r.get("hash")]
        if matching:
            row = matching[-1]
            tx = rpc.call("eth_getTransactionByHash", row["hash"])
            if tx is not None and tx["blockNumber"] is None:
                return row
        return None

    return wait_until(lookup, f"{kind} did not become pending")


def lifecycle(rpc, verify, folder, compiler):
    config = {
        "DMA_FACTORY": verify["addresses"]["PortFactory"],
        "DMA_REGISTRY": verify["addresses"]["PortRegistry"],
        "DMA_LENS": verify["addresses"]["PortLens"],
    }
    command = ["forge", "test", "--offline", "--match-test", "test_TokenlessAndLatchedLifecycles",
               "--fork-url", rpc.url, "--fork-block-number", str(verify["block"]),
               "--no-storage-caching", "-vv"]
    if compiler is not None:
        command.extend(("--use", compiler))
    with (folder / "lifecycle.log").open("wb") as out:
        child = subprocess.run(command, cwd=PROJECT, env={**os.environ, **config}, stdout=out, stderr=subprocess.STDOUT)
    require(child.returncode == 0 and "1 passed" in (folder / "lifecycle.log").read_text(),
            "deployed-address lifecycle verification failed")
    return {"argv": command, "env": config}


def recover_signed(rpc, proxy, folder, reset, wallet_path, signer, mode):
    reset()
    manifest = folder / f"{mode}.json"
    pass_file = wallet_path / "signer.password"
    key = wallet_path / "signer"
    options = ("--keystore", key, "--password-file", pass_file)
    rpc.call("anvil_setBalance", signer, hex(10**18))
    plan = invoke(proxy.rpc, "plan", manifest, f"{mode}-plan", signer)
    sender_nonce = plan["nonce"]
    stage = plan["stages"][0]
    rpc.call("evm_setAutomine", False)
    proxy.arm(mode if mode != "replacement" else None)
    execute = invocation(proxy.rpc, "execute", manifest, signer, *options, "--stop-after", NAMES[0])
    try:
        if mode in ("before", "after"):
            with process(execute, folder / f"{mode}-first.log") as child:
                require(proxy.cut.wait(20), "proxy did not interrupt the first send")
                stop(child)
            row = journal_rows(manifest)[0]
            require(row["raw"] == proxy.requests[0], "journal did not preserve the submitted bytes")
            require(nonce(rpc, signer) == sender_nonce, "nonce advanced before mining")
            visible = rpc.call("eth_getTransactionByHash", row["hash"])
            require((visible is None) == (mode == "before"), "interruption occurred at the wrong point")
            observed = len(proxy.lookups)
            with process(execute, folder / f"{mode}-resume.log") as child:
                resumed = pending(rpc, manifest, child, "deploy")
                require(resumed["hash"] == row["hash"] and resumed["raw"] == row["raw"], "restart changed transaction")
                if mode == "before":
                    require(proxy.requests == [row["raw"]] * 2, "resubmitted raw bytes differ")
                else:
                    wait_until(lambda: (row["hash"], True) in proxy.lookups[observed:],
                               "resumed process did not observe the original pending transaction")
                    require(proxy.requests == [row["raw"]], "pending transaction was unnecessarily resubmitted")
                    require(nonce(rpc, signer) == sender_nonce, "unresolved transaction changed nonce")
                rpc.call("evm_mine")
                require(child.wait(timeout=25) == 1, "expected stop after the first mined stage")
            receipt = rpc.call("eth_getTransactionReceipt", row["hash"])
            require(receipt["status"] == "0x1" and receipt["contractAddress"].lower() == stage["address"],
                    "original transaction did not deploy the factory")
            require(len(journal_rows(manifest)) == 1 and nonce(rpc, signer) == sender_nonce + 1,
                    "restart consumed more than one nonce")
            write_json(folder / f"{mode}-proxy.json", {"raw": proxy.requests, "visibility": proxy.lookups})
            return {
                "passed": True, "manifestSha256": file_hash(manifest), "hash": row["hash"],
                "rawRequestCount": len(proxy.requests), "observedBeforeRestart": visible is not None,
                "sameRaw": True, "receiptCount": 1, "nonceBefore": sender_nonce, "nonceAfter": sender_nonce + 1,
            }

        with process(execute, folder / "replacement-original.log") as child:
            original = pending(rpc, manifest, child, "deploy")
            stop(child)
        expected_replacement = cancellation_price(original["maxFeePerGas"], price(rpc)[2])
        cancel = invocation(proxy.rpc, "cancel", manifest, signer, *options)
        with process(cancel, folder / "replacement-cancel.log") as child:
            alternate = pending(rpc, manifest, child, "cancel")
            require(alternate["nonce"] == original["nonce"] and alternate["hash"] != original["hash"],
                    "replacement is not on the original nonce")
            require(alternate["maxFeePerGas"] == expected_replacement,
                    "replacement does not have the required fee increment")
            rpc.call("evm_mine")
            require(child.wait(timeout=25) == 1, "replacement should require replanning")
        replacement = rpc.call("eth_getTransactionReceipt", alternate["hash"])
        require(replacement["status"] == "0x1" and replacement["contractAddress"] is None
                and rpc.call("eth_getTransactionReceipt", original["hash"]) is None
                and rpc.call("eth_getCode", stage["address"], "latest") == "0x"
                and nonce(rpc, signer) == sender_nonce + 1, "replacement did not clear the original")
        invoke(proxy.rpc, "execute", manifest, "replacement-old-plan", signer, *options,
               status=1, rest="create and review a new manifest")
        rpc.call("evm_setAutomine", True)
        next_manifest = folder / "replacement-new.json"
        new_plan = invoke(proxy.rpc, "plan", next_manifest, "replacement-new-plan", signer)
        require(new_plan["nonce"] == sender_nonce + 1 and new_plan["stages"][0]["address"] != stage["address"],
                "nonce shift was not reflected in the new plan")
        verified = invoke(proxy.rpc, "execute", next_manifest, "replacement-new-execute", signer, *options)
        require(verified["passed"], "replacement deployment failed verification")
        write_json(folder / "replacement-proxy.json", {"raw": proxy.requests, "visibility": proxy.lookups})
        return {
            "passed": True, "manifestSha256": file_hash(manifest), "newManifestSha256": file_hash(next_manifest),
            "oldHash": original["hash"], "replacementHash": alternate["hash"], "originalMined": False,
            "originalAddressCode": "0x", "nonceBefore": sender_nonce, "nonceAfterReplacement": sender_nonce + 1,
            "maxFeePerGas": original["maxFeePerGas"], "replacementFeePerGas": alternate["maxFeePerGas"],
        }
    finally:
        rpc.call("evm_setAutomine", True)


def secret_needles(path, label):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    password = (path / (label + ".password")).read_bytes().strip()
    encrypted = json.loads((path / label).read_text())["crypto"]
    params = encrypted["kdfparams"]
    salt = bytes.fromhex(params["salt"])
    if encrypted["kdf"] == "scrypt":
        key = scrypt(password, salt=salt, n=params["n"], r=params["r"], p=params["p"], dklen=params["dklen"],
                     maxmem=256 * 1024 * 1024)
    else:
        require(encrypted["kdf"] == "pbkdf2" and params["prf"] == "hmac-sha256", "unsupported wallet derivation")
        key = pbkdf2_hmac("sha256", password, salt, params["c"], params["dklen"])
    require(encrypted["cipher"] == "aes-128-ctr", "unexpected wallet cipher")
    decryption = Cipher(algorithms.AES(key[:16]), modes.CTR(bytes.fromhex(encrypted["cipherparams"]["iv"]))).decryptor()
    private = decryption.update(bytes.fromhex(encrypted["ciphertext"])) + decryption.finalize()
    require(len(private) == 32, "invalid wallet material")
    return password.lower(), private.hex().encode()


def assert_no_material(needles, paths):
    for path in paths:
        require(all(needle not in path.read_bytes().lower() for needle in needles), "plaintext wallet material escaped")


def live_signing(read_only, folder, wallet_path, signer):
    manifest = folder / "live.json"
    initial_nonce = nonce(read_only, signer)
    require(read_only.call("eth_getBalance", signer, "latest") == "0x0", "test signer has funds")
    plan = invoke(read_only, "plan", manifest, "live-plan", signer)
    require(wallet_address(wallet_path, "signer").lower() == signer, "derived signer differs")
    stages = []
    for row in plan["stages"]:
        fees = Budget(row["maxFeePerGas"], row["gasLimit"], 0)
        code = construction(row["name"], row["args"])
        raw = sign(CHAIN_ID, transaction(signer, code), row["nonce"], fees,
                   wallet_path / "signer", wallet_path / "signer.password")
        decoded = json.loads(cast("decode-transaction", "--json", data=raw.encode()))
        if isinstance(decoded, str):
            decoded = json.loads(decoded)
        require(isinstance(decoded, dict), "invalid decoded transaction")
        require(decoded["signer"].lower() == signer and int(decoded["type"], 16) == 2, "wrong transaction signer or type")
        require(int(decoded["chainId"], 16) == CHAIN_ID and int(decoded["nonce"], 16) == row["nonce"],
                "wrong transaction chain or nonce")
        require(int(decoded["maxFeePerGas"], 16) == fees.max_fee <= CAP
                and int(decoded["maxPriorityFeePerGas"], 16) == 0 and decoded["to"] is None
                and int(decoded["gas"], 16) == fees.gas and int(decoded["value"], 16) == 0
                and digest(decoded["input"]) == row["initSha256"], "decoded transaction differs from manifest")
        stages.append({
            "name": row["name"], "signer": signer, "type": 2, "chainId": CHAIN_ID, "nonce": row["nonce"],
            "to": None, "maxFeePerGas": fees.max_fee, "maxPriorityFeePerGas": 0, "initSha256": row["initSha256"],
        })
    final_nonce = nonce(read_only, signer)
    require(initial_nonce == plan["nonce"] == final_nonce, "live signer nonce changed")
    return {
        "passed": True, "manifestSha256": file_hash(manifest), "manifest": manifest.name,
        "decoded": stages, "nonceBefore": initial_nonce, "nonceAfter": final_nonce,
    }


def address_profiles(read_only, fork, block, verify, runtime):
    factory, lens = (verify["addresses"][name] for name in ("PortFactory", "PortLens"))
    overrides = {factory: {"code": runtime["PortFactory"]}, lens: {"code": runtime["PortLens"]}}
    rows = []
    for target in TARGETS:
        call = {"to": lens, "data": cast("calldata", "getAddressProfile(address)", target)}
        observed_fork = fork.call("eth_call", call, hex(block), overrides)
        observed_live = read_only.call("eth_call", call, hex(block), overrides)
        require(observed_live == observed_fork and len(observed_live) == 2 + 6 * 64, "profile differs at fixed block")
        fields = [int(observed_live[2+i*64:2+(i+1)*64], 16) for i in range(6)]
        rows.append({
            "target": target, "codeSize": fields[0], "isEip7702": bool(fields[1]),
            "delegateTarget": "0x" + format(fields[2], "040x"), "hypeBalance": fields[3],
            "usdcBalance": fields[4], "dmaBalance": fields[5],
        })
    require(rows[0]["codeSize"] == 23 and rows[0]["isEip7702"]
            and rows[0]["delegateTarget"] == "0x000000009b1d0af20d8c6d0a44e162d11f9b8f00"
            and rows[1]["codeSize"] == 0 and rows[2]["codeSize"] > 23, "unexpected profile classifications")
    return rows


def gates(folder, read_only):
    missing = folder / "missing-wallet"
    manifest = folder / "gate.json"
    write_json(manifest, {"nonce": 0})
    invoke(Rpc(PUBLIC_RPC), "execute", manifest, "gate-remote-missing",
           status=1, rest="authorization")
    invoke(Rpc(PUBLIC_RPC), "execute", manifest, "gate-remote-hash", SENDER,
           "--authorize", "--keystore", missing, "--password-file", missing,
           status=1, rest="manifest hash")
    invoke(read_only, "execute", manifest, "gate-loopback", SENDER,
           "--keystore", missing, "--password-file", missing,
           status=1, rest="Anvil")
    return {"passed": True, "signatures": 0, "sends": 0}


def lens_batch(rpc, lens):
    accounts = [TARGETS[1]] * 200
    call = {"to": lens, "data": cast("calldata", "getPortsBatch(address[])", "[" + ",".join(accounts) + "]")}
    gas = rpc.number("eth_estimateGas", call)
    encoded = rpc.call("eth_call", call, "latest")
    require(len(encoded) == 2 + 64 * (2 + 11 * len(accounts))
            and int(encoded[66:130], 16) == len(accounts), "lens batch did not return 200 records")
    return {"size": len(accounts), "estimatedGas": gas, "returnedBytes": (len(encoded) - 2) // 2}


def check(args):
    started = time.monotonic()
    report = {"utc": utc(), "block": args.block, "cases": {}}
    folder = args.state.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    read_only = Rpc(f"http://127.0.0.1:{args.relay_port}/{CHAIN_ID}")
    fork = Rpc(f"http://127.0.0.1:{args.anvil_port}")
    relay_cmd = [sys.executable, str(SCRIPTS / "rpc.py"), "--port", str(args.relay_port)]
    anvil_cmd = ["anvil", "--host", "127.0.0.1", "--port", str(args.anvil_port), "--accounts", "0",
                 "--fork-url", read_only.url, "--fork-block-number", str(args.block), "--chain-id", str(CHAIN_ID),
                 "--disable-min-priority-fee", "--silent"]
    report["argv"] = {"relay": relay_cmd, "anvil": anvil_cmd}
    cases = report["cases"]

    with process(relay_cmd, folder / "relay.log", env={**os.environ, "RPC_STATE_DIR": str(folder)},
                 ready=lambda: read_only.number("eth_chainId") == CHAIN_ID), \
         process(anvil_cmd, folder / "anvil.log", ready=lambda: fork.number("eth_chainId") == CHAIN_ID):
        check_anvil(fork)
        snapshot = fork.call("evm_snapshot")

        def reset():
            nonlocal snapshot
            require(fork.call("evm_revert", snapshot), "snapshot restoration failed")
            snapshot = fork.call("evm_snapshot")

        fork.call("anvil_setBalance", SENDER, hex(10**18))
        normal = folder / "normal.json"
        invoke(fork, "plan", normal, "normal-plan")
        invoke(fork, "execute", normal, "normal-execute")
        verified = invoke(fork, "verify", normal, "normal-verify", SENDER, "--output", folder / "deployment.json")
        cases["normal"] = {"passed": verified["passed"], "manifestSha256": file_hash(normal),
                           "lifecycle": lifecycle(fork, verified, folder, args.compiler),
                           "lensBatch": lens_batch(fork, verified["addresses"]["PortLens"]),
                           "implementationCreateGas": fork.number("eth_estimateGas", transaction(
                               SENDER, creation("Port", "f(address,address,address)", verified["constructorArgs"]["Port"])
                           ))}
        runtime = {name: fork.call("eth_getCode", verified["addresses"][name], "latest")
                   for name in ("PortFactory", "PortLens")}
        reset()
        cases["profiles"] = {"passed": True, "values": address_profiles(read_only, fork, args.block, verified, runtime)}
        write_json(folder / "result.json", report)

        for count, name in enumerate(NAMES, 1):
            reset()
            fork.call("anvil_setBalance", SENDER, hex(10**18))
            manifest = folder / f"restart-{count}.json"
            invoke(fork, "plan", manifest, f"restart-{count}-plan")
            invoke(fork, "execute", manifest, f"restart-{count}-first", SENDER, "--stop-after", name,
                   status=1, rest=f"stopped after {name}")
            before = journal_rows(manifest)
            require(len(before) == count and all(row.get("status") == 1 for row in before), "stop occurred too early")
            result = invoke(fork, "execute", manifest, f"restart-{count}-resume")
            after = journal_rows(manifest)
            require(len(after) == len(NAMES) and [r["hash"] for r in after[:count]] == [r["hash"] for r in before],
                    "restart duplicated a deployment")
            cases[f"restartAfter{name}"] = {"passed": result["passed"], "manifestSha256": file_hash(manifest)}

        for label, code in (("contract", "0x60006000f3"), ("designation", "0xef0100" + "11" * 20)):
            reset()
            fork.call("anvil_setCode", SENDER, code)
            invoke(fork, "plan", folder / f"reject-{label}.json", f"reject-{label}",
                   status=1, rest="sender must have no code")
            cases[f"reject-{label}"] = {"passed": True}
        cases["gates"] = gates(folder, read_only)
        write_json(folder / "result.json", report)

        with tempfile.TemporaryDirectory(prefix="signing-", dir=folder) as temp:
            path = Path(temp)
            signer = make_wallet(path, "signer").lower()
            with SendProxy(fork, args.proxy_port) as proxy:
                for mode in ("before", "after", "replacement"):
                    cases[mode] = recover_signed(fork, proxy, folder, reset, path, signer, mode)
                    write_json(folder / "result.json", report)
            cases["live"] = live_signing(read_only, folder, path, signer)
            needles = secret_needles(path, "signer")
            assert_no_material(needles, [p for p in folder.iterdir() if p.is_file()])
        require(not path.exists(), "temporary wallet files survived")
        cases["live"].update(plaintextMatches=0, walletFilesDeleted=True)

    records = [json.loads(line) for line in (folder / "rpc.jsonl").read_text().splitlines()]
    forbidden = [row for row in records if any(m in ("eth_sendRawTransaction", "eth_sendTransaction")
                                             for m in row["methods"])]
    require(not forbidden, "relay received a send request during verification")
    report["upstream"] = {"requests": len(records), "http429": sum(r.get("status") == 429 for r in records), "sends": 0}
    report["seconds"] = round(time.monotonic() - started, 3)
    write_json(folder / "result.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--block", type=int, default=18811000)
    parser.add_argument("--relay-port", type=int, default=int(os.environ.get("DMA_RELAY_PORT", "18873")))
    parser.add_argument("--anvil-port", type=int, default=int(os.environ.get("DMA_ANVIL_PORT", "18874")))
    parser.add_argument("--proxy-port", type=int, default=int(os.environ.get("DMA_PROXY_PORT", "18875")))
    parser.add_argument("--compiler")
    args = parser.parse_args()
    print(json.dumps(check(args), indent=2))


if __name__ == "__main__":
    main()
