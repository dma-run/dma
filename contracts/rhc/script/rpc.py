"""Robinhood Chain reads and a loopback-only fork transport. No request bodies are logged."""
from collections import Counter
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import re
import socket
import threading
import time
from urllib.parse import urlsplit

CHAIN = 4663
PUBLIC = "https://rpc.mainnet.chain.robinhood.com"
AGENT = "dma-rhc-v2/1.0"
READ = frozenset({
    "eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_getBlockByHash", "eth_getCode",
    "eth_getBalance", "eth_getTransactionCount", "eth_getStorageAt", "eth_call", "eth_estimateGas",
    "eth_feeHistory", "eth_gasPrice", "eth_getTransactionReceipt", "eth_getTransactionByHash",
    "eth_getLogs", "eth_getProof", "eth_maxPriorityFeePerGas", "net_version", "web3_clientVersion",
})
OPTIONAL = frozenset({"eth_getTransactionReceipt", "eth_getTransactionByHash"})
VOID = frozenset({"anvil_setBalance", "anvil_setCode", "anvil_setNonce", "evm_setAutomine", "evm_mine"})
LOCAL_ONLY = frozenset({"anvil_nodeInfo", "anvil_setBalance", "anvil_setCode", "anvil_setNonce",
                        "evm_snapshot", "evm_revert", "evm_setAutomine", "evm_mine",
                        "anvil_dropTransaction", "eth_sendRawTransaction"})


class RpcError(RuntimeError):
    def __init__(self, method, code, category):
        self.method, self.code, self.category = method, code, category
        super().__init__(f"{method} failed ({category}, code {code})")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def quantity(value):
    require(isinstance(value, str) and re.fullmatch("0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)", value),
            "invalid RPC quantity")
    return int(value, 16)


def data(value, size=None):
    require(isinstance(value, str) and re.fullmatch("0x(?:[0-9a-fA-F]{2})*", value), "invalid RPC data")
    require(size is None or len(value) == 2 + size * 2, "wrong RPC data length")
    return bytes.fromhex(value[2:])


def loopback(url):
    return bool(isinstance(url, str) and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url)
                and urlsplit(url).port)


def ipv4_connection(address, timeout, source_address=None):
    host, port = address
    last_error = None
    for family, kind, proto, _, endpoint in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(endpoint)
            return sock
        except OSError as exc:
            last_error = exc
            sock.close()
    raise last_error or OSError("no IPv4 address")


class Rpc:
    def __init__(self, url=PUBLIC, *, attempts=5):
        self.local = loopback(url)
        require(self.local or url == PUBLIC, "only the official read endpoint or IPv4 loopback is supported")
        self.url = url
        self.attempts = attempts
        self.counts = Counter()
        self.blocked = Counter()
        self.failures = Counter()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._connection = None

    def close(self):
        if self._connection:
            self._connection.close()
            self._connection = None

    def _exchange(self, payload):
        if not self._connection:
            endpoint = urlsplit(self.url)
            if self.local:
                self._connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=30)
            else:
                self._connection = http.client.HTTPSConnection(endpoint.hostname, timeout=18)
                self._connection._create_connection = ipv4_connection
        self._connection.request("POST", "/", json.dumps(payload).encode(),
                                 {"Content-Type": "application/json", "User-Agent": AGENT})
        response = self._connection.getresponse()
        return response.status, response.read()

    def call(self, method, *params):
        if method not in READ and not (self.local and method in LOCAL_ONLY):
            self.blocked[method] += 1
            raise RpcError(method, -32601, "blocked")
        attempts = 1 if method not in READ else self.attempts
        payload = dict(jsonrpc="2.0", id=next(self._ids), method=method, params=params)
        with self._lock:
            for i in range(attempts):
                self.counts[method] += 1
                try:
                    status, raw = self._exchange(payload)
                    result = self._decode(method, payload["id"], status, raw)
                    return result
                except (OSError, http.client.HTTPException):
                    failure = RpcError(method, 0, "transport")
                    self.close()
                except RpcError as exc:
                    failure = exc
                self.failures[failure.category] += 1
                if failure.category not in {"rate", "empty", "null", "transport", "busy"} or i + 1 == attempts:
                    raise failure
                time.sleep((1 if failure.category == "rate" else 0.25) * 2**i)
        raise RuntimeError("empty retry policy")

    @staticmethod
    def _decode(method, request_id, status, raw):
        if status == 429:
            raise RpcError(method, status, "rate")
        if status in (408, 502, 503, 504):
            raise RpcError(method, status, "busy")
        if not raw.strip() or raw.strip() == b"null":
            raise RpcError(method, status, "empty")
        try:
            reply = json.loads(raw)
        except (ValueError, UnicodeError):
            raise RpcError(method, status, "malformed") from None
        if not isinstance(reply, dict) or reply.get("id") != request_id or reply.get("jsonrpc") != "2.0":
            raise RpcError(method, status, "malformed")
        if "error" in reply:
            error = reply["error"]
            if not isinstance(error, dict) or "result" in reply:
                raise RpcError(method, status, "malformed")
            code, msg = error.get("code"), str(error.get("message", "")).lower()
            if code in (-32005, -32017) or "rate limit" in msg or "too many requests" in msg:
                category = "rate"
            elif code == 3 or "execution reverted" in msg:
                category = "revert"
            elif any(s in msg for s in ("temporarily", "unavailable", "timeout")):
                category = "busy"
            else:
                category = "rpc"
            raise RpcError(method, code, category)
        if status != 200 or "result" not in reply:
            raise RpcError(method, status, "malformed")
        result = reply["result"]
        if result is None and method not in OPTIONAL and method not in VOID:
            raise RpcError(method, status, "null")
        return result

    def number(self, method, *params):
        return quantity(self.call(method, *params))

    def quote(self, tx, block):
        try:
            value = data(self.call("eth_call", tx, block), 64)
        except RpcError as exc:
            if exc.category == "revert":
                return None
            raise
        amount = int.from_bytes(value[:32], "big")
        return amount if amount else None

    def evidence(self):
        return dict(endpoint=self.url, counts=dict(self.counts), blocked=dict(self.blocked), errors=dict(self.failures))


def check_block(rpc, number, expected_hash):
    require(rpc.number("eth_chainId") == CHAIN, "wrong chain")
    header = rpc.call("eth_getBlockByNumber", hex(number), False)
    require(quantity(header["number"]) == number and header["hash"].lower() == expected_hash,
            "pinned block changed")
    return header


@contextmanager
def read_proxy(upstream, number, expected_hash):
    """Serve a single fork. All upstream requests go through the read whitelist."""
    require(not upstream.local, "fork upstream must be public read-only")
    check_block(upstream, number, expected_hash)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def dispatch(self, item):
            method = item["method"]
            params = item.get("params", [])
            out = {"jsonrpc": "2.0", "id": item["id"]}
            try:
                result = upstream.call(method, *params)
                if method == "eth_getBlockByNumber" and params[0] == hex(number):
                    require(result["hash"].lower() == expected_hash, "pinned block changed")
                out["result"] = result
            except RpcError as exc:
                out["error"] = {"code": exc.code if isinstance(exc.code, int) else -32000, "message": exc.category}
            except (ValueError, RuntimeError, KeyError, TypeError):
                out["error"] = {"code": -32000, "message": "read failed"}
            return out

        def do_POST(self):
            try:
                size = int(self.headers["Content-Length"])
                if self.path != "/" or not 1 <= size <= 2_000_000:
                    self.send_error(400)
                    return
                item = json.loads(self.rfile.read(size))
                reply = [self.dispatch(row) for row in item] if isinstance(item, list) else self.dispatch(item)
                raw = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (ValueError, OSError, TypeError, KeyError):
                self.close_connection = True

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
            upstream.close()
