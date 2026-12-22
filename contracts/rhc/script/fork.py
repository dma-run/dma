"""Run full protocol tests on a hash-pinned Robinhood Chain fork."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading

from rpc import READ, Rpc, check_block, data, quantity, read_proxy, require

ROOT = Path(__file__).resolve().parents[1]
PINS = Path(__file__).with_name("pins.json")
STATE = ROOT / ".runtime" / "fork"
CASES = {
    "MarketFork": {"testDirectSPY", "testDirectNVDA", "testDirectMU", "testTwoHopWEIGHTS",
                   "testMixedAtomicAndPreexistingIdle", "testActivatedThenDelayedDirect", "testLadderAndCancellation"},
    "HookFork": {"testDirect300bps", "testViaEthBase", "testViaEth200bps"},
}


def new_pin(rpc):
    head = rpc.number("eth_blockNumber")
    block = head - 32
    header = rpc.call("eth_getBlockByNumber", hex(block), False)
    require(quantity(header["number"]) == block, "header mismatch")
    data(header["hash"], 32)
    return block, header["hash"].lower()


class PinnedReads(Rpc):
    """Reuse only immutable, explicitly block-tagged state reads for a verified block."""
    METHODS = frozenset({"eth_getBalance", "eth_getTransactionCount", "eth_getStorageAt", "eth_getCode"})

    def __init__(self, number, block_hash):
        super().__init__()
        self.block_number = number
        self.block_hash = block_hash
        self.state = {}
        self.hits = 0
        self.lock = threading.Lock()
        STATE.mkdir(parents=True, exist_ok=True)
        self.path = STATE / (str(number) + "-" + block_hash + ".jsonl")
        if self.path.is_file():
            for line in self.path.read_text().splitlines():
                key, value = json.loads(line)
                self.state[key] = value

    def call(self, method, *params):
        if method not in self.METHODS or not params or params[-1] != hex(self.block_number):
            return super().call(method, *params)
        key = json.dumps([method, *params], separators=(",", ":"))
        with self.lock:
            if key in self.state:
                self.hits += 1
                return self.state[key]
            result = super().call(method, *params)
            if method in ("eth_getBalance", "eth_getTransactionCount"):
                quantity(result)
            else:
                data(result, 32 if method == "eth_getStorageAt" else None)
            self.state[key] = result
            with self.path.open("a") as out:
                print(json.dumps([key, result]), file=out)
            return result

    def evidence(self):
        return {**super().evidence(), "block": self.block_number, "hash": self.block_hash,
                "cacheHits": self.hits, "cacheEntries": len(self.state),
                "cacheSha256": hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.exists() else None}


def run(suite, number, block_hash):
    rpc = PinnedReads(number, block_hash)
    try:
        with read_proxy(rpc, number, block_hash) as url:
            print(f"{suite} block={number} hash={block_hash}", flush=True)
            result = subprocess.run([
                "forge", "test", "--offline", "--color", "never", "--no-storage-caching",
                "--fork-url", url, "--fork-block-number", str(number), "--threads", "1",
                "--match-contract", "^" + suite + "$", "-vv",
            ], cwd=ROOT, env={**os.environ, "RHC_FORK_BLOCK": str(number)}, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True)
            print(result.stdout)
            require(result.returncode == 0, f"{suite} failed ({result.returncode})")
            passed = re.findall(r"^\[PASS\] (\w+)\(", result.stdout, re.M)
            require(set(passed) == CASES[suite] and len(passed) == len(CASES[suite])
                    and "[SKIP]" not in result.stdout, "incomplete fork suite")
            check_block(rpc, number, block_hash)
            require(not (set(rpc.counts) - READ), "write method forwarded")
    finally:
        print(json.dumps(rpc.evidence()), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    args = parser.add_mutually_exclusive_group()
    args.add_argument("--fresh", action="store_true", help="use one recent block for both suites")
    args.add_argument("--pin", nargs=2, metavar=("BLOCK", "HASH"))
    parser.add_argument("--suite", choices=CASES)
    opts = parser.parse_args()
    pins = json.loads(PINS.read_text())
    if opts.fresh or opts.pin:
        rpc = Rpc()
        try:
            number, block_hash = new_pin(rpc) if opts.fresh else (int(opts.pin[0]), opts.pin[1].lower())
            data(block_hash, 32)
            check_block(rpc, number, block_hash)
            pins = {k: (number, block_hash) for k in CASES}
        finally:
            rpc.close()
    for suite in ([opts.suite] if opts.suite else CASES):
        run(suite, *pins[suite])


if __name__ == "__main__":
    main()
