"""Loopback RPC transport with explicit routing and a read-only default."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler, Request

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = Path(os.environ.get("RPC_STATE_DIR", ROOT / ".runtime/deployment"))
CHAIN_ID = 99901
PUBLIC_RPC = "https://rpc.elysium.kinetiq.xyz"
FALLBACK_RPC = "https://elysium.drpc.org"
AGENT = "dma"
READ_METHODS = frozenset({
    "eth_blobBaseFee", "eth_blockNumber", "eth_call", "eth_chainId", "eth_createAccessList",
    "eth_estimateGas", "eth_feeHistory", "eth_gasPrice", "eth_getBalance",
    "eth_getBlockByHash", "eth_getBlockByNumber", "eth_getBlockReceipts",
    "eth_getCode", "eth_getLogs", "eth_getProof", "eth_getStorageAt",
    "eth_getTransactionByBlockHashAndIndex", "eth_getTransactionByBlockNumberAndIndex",
    "eth_getTransactionByHash", "eth_getTransactionCount", "eth_getTransactionReceipt",
    "eth_maxPriorityFeePerGas", "net_version", "web3_clientVersion",
})
LOOPBACK = build_opener(ProxyHandler({}))
LOG_LOCK = threading.Lock()
IDS = itertools.count(1)
HEADER_METHOD = "eth_getBlockByNumber"
REQUIRED_RESULTS = READ_METHODS - {
    "eth_getTransactionByHash", "eth_getTransactionReceipt",
    "eth_getTransactionByBlockHashAndIndex", "eth_getTransactionByBlockNumberAndIndex",
}


class RpcError(RuntimeError):
    def __init__(self, method, error):
        self.method = method
        self.error = error
        super().__init__(f"{method}: RPC error {error.get('code') if isinstance(error, dict) else error}")


def utc():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value, durable=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(value, indent=2) + "\n")
        if durable:
            stream.flush()
            os.fsync(stream.fileno())
    temp.replace(path)
    if durable:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def is_loopback(url):
    endpoint = urlsplit(url)
    return endpoint.scheme == "http" and endpoint.hostname == "127.0.0.1" and endpoint.port is not None


def record_rpc(row):
    with LOG_LOCK:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        with (RUNTIME / "rpc.jsonl").open("a") as out:
            out.write(json.dumps({"utc": utc(), **row}) + "\n")


def upstream(url, request, attempts=1, deadline=None, *, source=None, before=None, wait_for_quota=False):
    """Use curl for IPv4 and never print request/response payloads on failure."""
    encoded = json.dumps(request).encode()
    for attempt in range(attempts):
        if before is not None:
            waiting = time.monotonic()
            before()
            if wait_for_quota and deadline is not None:
                deadline += time.monotonic() - waiting
        started = time.monotonic()
        remaining = 15 if deadline is None else min(15, deadline - started)
        if remaining < .001:
            raise RpcError("upstream", {"code": 408})
        # Both endpoint credentials and transaction data stay off the command line.
        config = "url = " + json.dumps(url) + "\ndata-binary = " + json.dumps(encoded.decode()) + "\n"
        result = subprocess.run(
            ["curl", "--disable", "-4", "-s", "--max-time", f"{remaining:.3f}",
             "-H", f"User-Agent: {AGENT}", "-H", "Content-Type: application/json",
             "--write-out", "\n%{http_code}", "-K", "-"],
            input=config.encode(), capture_output=True,
        )
        raw, _, status_bytes = result.stdout.rpartition(b"\n")
        status = int(status_bytes) if status_bytes.isdigit() else 0
        try:
            reply = json.loads(raw)
        except (ValueError, UnicodeError):
            reply = None
        rows = reply if isinstance(reply, list) else [reply]
        errors = [row["error"].get("code") for row in rows if isinstance(row, dict) and "error" in row]
        methods = [row.get("method", "info") for row in (request if isinstance(request, list) else [request])]
        record_rpc({"methods": methods, "source": source, "ms": round((time.monotonic() - started) * 1000),
               "status": status, "errors": errors, "retry": attempt})
        requests = request if isinstance(request, list) else [request]
        methods_by_id = {r["id"]: r["method"] for r in requests}
        transient_rpc = any(
            row.get("error", {}).get("code") in (-32005, -32017, -32603)
            or (row.get("error", {}).get("code") == -32000 and any(
                word in row["error"].get("message", "").lower()
                for word in ("rate limit", "temporar", "timeout", "unavailable")
            ))
            or ("result" in row and row["result"] is None and methods_by_id.get(row.get("id")) in REQUIRED_RESULTS)
            for row in rows
            if isinstance(row, dict)
        )
        if 200 <= status < 300 and reply is not None and not transient_rpc:
            return reply, raw
        # Some providers carry a definite JSON-RPC rejection in an HTTP 4xx.
        if (methods == ["eth_sendRawTransaction"] and 400 <= status < 500 and status not in (408, 429)
                and isinstance(reply, dict) and "error" in reply):
            return reply, raw
        retryable = status in (0, 408, 429) or status >= 500 or transient_rpc
        if not retryable or attempt + 1 == attempts:
            raise RpcError("upstream", {"code": next((c for c in errors if c is not None),
                                                     status or result.returncode)})
        pause = 2**attempt / 2
        if deadline is not None:
            pause = min(pause, max(0, deadline - time.monotonic()))
        time.sleep(pause)
    raise AssertionError("empty retry policy")


class Rpc:
    def __init__(self, url):
        self.url = url

    def _request(self, payload, timeout=None):
        if is_loopback(self.url):
            request = Request(self.url, json.dumps(payload).encode(),
                              {"Content-Type": "application/json", "User-Agent": AGENT})
            with LOOPBACK.open(request, timeout=100 if timeout is None else timeout) as response:
                return json.load(response)
        items = payload if isinstance(payload, list) else [payload]
        deadline = None if timeout is None else time.monotonic() + timeout
        rows = forward(items, active=self.url, deadline=deadline)
        return rows if isinstance(payload, list) else rows[0]

    def call(self, method, *params, timeout=None):
        payload = {"jsonrpc": "2.0", "id": next(IDS), "method": method, "params": list(params)}
        response = self._request(payload, timeout)
        if isinstance(response, dict) and "result" in response and method in REQUIRED_RESULTS:
            for delay in (.125, .25, .5):
                if response["result"] is not None:
                    break
                time.sleep(delay)
                response = self._request(payload, timeout)
                if not isinstance(response, dict) or "result" not in response:
                    break
        if not isinstance(response, dict) or ("result" not in response and "error" not in response):
            raise RpcError(method, {"code": "invalid response", "message": "Malformed RPC reply"})
        if response.get("id") != payload["id"]:
            raise RpcError(method, {"code": "mismatched id", "message": "Unexpected RPC response ID"})
        if "error" in response:
            raise RpcError(method, response["error"])
        if response["result"] is None and method in REQUIRED_RESULTS:
            raise RpcError(method, {"code": "invalid response", "message": "Required RPC result unavailable"})
        return response["result"]

    def batch(self, calls):
        if len(calls) > 20:
            raise ValueError("use at most 20 requests per batch")
        payload = [{"jsonrpc":"2.0", "id":next(IDS), "method":method, "params":params}
                   for method, params in calls]
        response = self._request(payload)
        if not isinstance(response, list) or len(response) != len(payload):
            raise RpcError("batch", {"code": "wrong response count"})
        by_id = {row["id"]: row for row in response}
        results = []
        for request in payload:
            row = by_id.get(request["id"])
            if row is None or "error" in row:
                raise RpcError(request["method"], (row or {}).get("error", {"code": "missing response"}))
            results.append(row["result"])
        return results

    def header(self, block="latest", timeout=10):
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RpcError(HEADER_METHOD, {"code": "missing header"})
            header = self.call(HEADER_METHOD, block, False, timeout=remaining)
            if header is not None:
                return header
            time.sleep(min(.25, max(0, deadline - time.monotonic())))

    def number(self, method, *params):
        return int(self.call(method, *params), 16)


def forward(items, allow_broadcast=False, active=None, deadline=None):
    active = active or os.environ.get("ELYSIUM_RPC_URL", PUBLIC_RPC)
    fallback = os.environ.get("ELYSIUM_RPC_FALLBACK", FALLBACK_RPC)
    response = []
    permitted = []
    for item in items:
        method = item.get("method")
        if method == "relayIdentity":
            identity = {"upstreamHash": sha256(active.encode()).hexdigest(), "sendEnabled": allow_broadcast}
            response.append({"jsonrpc": "2.0", "id": item.get("id"), "result": identity})
        elif method in READ_METHODS or method == "eth_sendRawTransaction" and allow_broadcast:
            permitted.append(item)
        else:
            record_rpc({"methods": [method], "blocked": True})
            response.append({"jsonrpc": "2.0", "id": item.get("id"),
                             "error": {"code": -32601, "message": "RPC method blocked"}})

    def send(url, batch, attempts):
        outgoing = batch if len(batch) > 1 else batch[0]
        replies, _ = upstream(url, outgoing, attempts=attempts, deadline=deadline)
        return replies if isinstance(replies, list) else [replies]

    for start in range(0, len(permitted), 20):
        batch = permitted[start:start + 20]
        try:
            if "drpc.org" in urlsplit(active).netloc and len(batch) > 3:
                raise RpcError("batch", {"code": -32005})
            response.extend(send(active, batch, 1))
        except RpcError:
            for offset in range(0, len(batch), 3):
                group = batch[offset:offset + 3]
                can_fallback = all(item["method"] in READ_METHODS for item in group)
                if fallback == FALLBACK_RPC:
                    can_fallback &= all(item["method"] != "eth_getLogs" or free_log_range(item)
                                        for item in group)
                try:
                    response.extend(send(fallback if can_fallback else active, group,
                                         3 if can_fallback or group[0]["method"] in READ_METHODS else 1))
                except RpcError:
                    response.extend({"jsonrpc": "2.0", "id": item.get("id"),
                                     "error": {"code": -32000, "message": "Upstream unavailable"}}
                                    for item in group)
    return response


def free_log_range(item):
    params = item.get("params") or []
    bounds = params[0] if params else {}
    if "blockHash" in bounds:
        return True
    try:
        return 0 <= int(bounds["toBlock"], 16) - int(bounds["fromBlock"], 16) < 100
    except (KeyError, ValueError, TypeError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18770)
    parser.add_argument("--allow-broadcast", action="store_true")
    args = parser.parse_args()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/99901":
                self.send_error(404)
                return
            try:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                items = payload if isinstance(payload, list) else [payload]
                rows = forward(items, args.allow_broadcast)
                response = json.dumps(rows if isinstance(payload, list) else rows[0]).encode()
            except (KeyError, ValueError, TypeError, IndexError):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
