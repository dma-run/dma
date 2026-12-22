"""Small, IPv4-only JSON-RPC transport. Never log untrusted responses or payloads."""
from collections import Counter
import http.client
from itertools import count
import json
import re
import socket
import time
from urllib.parse import urlsplit

from eth_abi import decode, encode
from eth_abi.exceptions import DecodingError
from eth_utils import keccak

CHAIN = 4663
PUBLIC = "https://rpc.mainnet.chain.robinhood.com"
MULTI = "0xca11bde05977b3631167028862be2a173976ca11"
READ = frozenset({
    "eth_chainId", "eth_getBlockByNumber", "eth_blockNumber", "eth_getLogs", "eth_getCode",
    "eth_getTransactionReceipt", "eth_getTransactionByHash", "eth_getTransactionCount", "eth_gasPrice",
    "eth_estimateGas", "eth_feeHistory", "eth_call", "eth_getBalance", "web3_clientVersion",
})
OPTIONAL = {"eth_getTransactionReceipt", "eth_getTransactionByHash"}
TRANSIENT = {"rate_limit", "unavailable", "transport", "null", "state_unavailable"}
SEND = "eth_sendRawTransaction"
AGGREGATE = "aggregate3((address,bool,bytes)[])"
REVERTS = {keccak(text=name + "()")[:4].hex(): name for name in (
    "BelowFloor", "NotDue", "Underfunded", "LatchMissing", "Ended", "InvalidSpec", "BadSecret",
    "DeadlineNotReached", "SweepNotAllowed", "NotOwner", "BudgetTooSmall", "DuplicateLegToken", "ZeroPriceCap"
)}


class Failure(RuntimeError):
    """Only locally defined, safe reason codes cross trust boundaries."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def require(ok, reason="invalid_data"):
    if not ok:
        raise Failure(reason)


def unhex(value, size=None):
    require(isinstance(value, str) and re.fullmatch("0x(?:[a-fA-F0-9]{2})*", value)
            and (size is None or len(value) == 2 + size * 2), "invalid_hex")
    return bytes.fromhex(value[2:])


def hx(data):
    return "0x" + data.hex()


def quantity(value):
    require(isinstance(value, str) and re.fullmatch("0x(?:0|[1-9a-fA-F][a-fA-F0-9]{0,63})", value),
            "invalid_quantity")
    return int(value, 16)


def calldata(signature, types=(), values=()):
    return hx(keccak(text=signature)[:4] + encode(types, values))


def result(types, raw):
    data = unhex(raw) if isinstance(raw, str) else raw
    try:
        values = decode(types, data)
        require(encode(types, values) == data, "invalid_abi")
        return values
    except (DecodingError, TypeError, OverflowError, ValueError):
        raise Failure("invalid_abi") from None


def loopback(url):
    return bool(isinstance(url, str) and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", url)
                and int(url.rsplit(":", 1)[-1]) <= 65535)


def ipv4(address, timeout, source_address=None):
    for family, kind, proto, _, endpoint in socket.getaddrinfo(*address, socket.AF_INET, socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            sock.connect(endpoint)
            return sock
        except OSError:
            sock.close()
    raise OSError("no IPv4 endpoint")


def unpack(response, method, ident):
    require(isinstance(response, dict) and response.get("jsonrpc") == "2.0" and
            response.get("id") == ident, "bad_response")
    if "error" in response:
        err = response["error"]
        require(isinstance(err, dict) and "result" not in response, "bad_response")
        code, message = err.get("code"), str(err.get("message", "")).lower()
        if "rate limit" in message or "too many requests" in message:
            raise Failure("rate_limit")
        if method == "eth_getLogs" and any(term in message for term in (
                "range", "response size", "results", "limit exceeded", "query returned", "too many logs")):
            raise Failure("range_limit")
        if code in (-32005, -32017):
            raise Failure("rate_limit")
        if code == 3 or "execution reverted" in message:
            raw = err.get("data")
            tag = raw[2:10].lower() if isinstance(raw, str) and raw.startswith("0x") else ""
            raise Failure(REVERTS.get(tag, "revert"))
        if method == "eth_call" and any(term in message for term in ("out of gas", "exceeds allowance",
                                                                   "gas required exceeds", "gas cap")):
            raise Failure("range_limit")
        if any(term in message for term in ("missing trie", "historical state", "state is not available")):
            raise Failure("state_unavailable")
        if any(term in message for term in ("timeout", "temporarily", "unavailable", "timed out")):
            raise Failure("unavailable")
        raise Failure("rpc_error")
    require("result" in response, "bad_response")
    value = response["result"]
    require(value is not None or method in OPTIONAL, "null")
    return value


class Rpc:
    """One connection per lane. Submissions require a verified endpoint and deployment."""

    def __init__(self, url=PUBLIC, *, attempts=4, timeout=12, pause=time.sleep, min_interval=.10,
                 log_interval=0):
        self.local = loopback(url)
        require(url == PUBLIC or self.local, "invalid_endpoint")
        self.url = url
        self.ids = count(1)
        self.attempts, self.timeout, self.pause = attempts, timeout, pause
        self.min_interval = 0 if self.local else min_interval
        self.last = 0
        self.log_interval, self.last_log = log_interval, 0
        self.counts, self.errors, self.calls = Counter(), Counter(), Counter()
        self.batches = self.requests = 0
        self.connection = None
        self.armed = False

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def exchange(self, payload):
        if not self.connection:
            endpoint = urlsplit(self.url)
            cls = http.client.HTTPConnection if self.local else http.client.HTTPSConnection
            self.connection = cls(endpoint.hostname, endpoint.port, timeout=self.timeout)
            self.connection._create_connection = ipv4
        wait = self.last + self.min_interval - time.monotonic()
        # A JSON-RPC array also consumes the public endpoint's per-method quota.
        if not self.local and isinstance(payload, list):
            wait = max(wait, self.last + .075 * len(payload) - time.monotonic())
        logs = not isinstance(payload, list) and payload["method"] == "eth_getLogs"
        if logs:
            wait = max(wait, self.last_log + self.log_interval - time.monotonic())
        if wait > 0:
            self.pause(wait)
        self.last = time.monotonic()
        if logs:
            self.last_log = self.last
        self.connection.request("POST", "/", json.dumps(payload, separators=(",", ":")).encode(),
                                {"User-Agent": "dma-rhc-v2/2", "Content-Type": "application/json"})
        response = self.connection.getresponse()
        raw = response.read(32 * 1024 * 1024)
        if len(raw) >= 32 * 1024 * 1024:
            self.close()
            raise Failure("range_limit")
        if response.status == 413:
            raise Failure("range_limit")
        if response.status == 429:
            raise Failure("rate_limit")
        if response.status >= 500 or response.status == 408:
            raise Failure("unavailable")
        require(200 <= response.status < 300, "http_error")
        require(raw.strip() not in (b"", b"null"), "null")
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise Failure("bad_response") from None

    def _invoke(self, method, params, lane):
        require(method in READ or self.local and method == "anvil_nodeInfo" or
                method == SEND and self.armed and (self.local or self.url == PUBLIC),
                "method_disabled")
        ident = next(self.ids)
        payload = dict(jsonrpc="2.0", id=ident, method=method, params=params)
        attempts = 1 if method == SEND else self.attempts
        for i in range(attempts):
            self.requests += 1
            self.counts[method] += 1
            self.calls[lane] += 1
            try:
                return unpack(self.exchange(payload), method, ident)
            except (OSError, http.client.HTTPException):
                self.close()
                reason = "transport"
            except Failure as err:
                reason = err.reason
            self.errors[reason] += 1
            if reason not in TRANSIENT or i + 1 == attempts:
                raise Failure(reason) from None
            if reason == "state_unavailable":
                self.close()
            self.pause((1 if reason == "rate_limit" else .25) * 2**i)
        raise Failure("invalid_attempts")

    def call(self, method, *params, lane="read"):
        return self._invoke(method, params, lane)

    def number(self, method, *params):
        return quantity(self.call(method, *params))

    def header(self, block="latest"):
        tag = hex(block) if isinstance(block, int) else block
        h = self.call("eth_getBlockByNumber", tag, False)
        return self.parse_header(h, tag)

    @staticmethod
    def parse_header(h, tag):
        require(isinstance(h, dict), "bad_header")
        height = quantity(h.get("number"))
        require(tag == "latest" or tag == hex(height), "wrong_height")
        digest = hx(unhex(h.get("hash"), 32))
        return dict(block=height, hash=digest, timestamp=quantity(h.get("timestamp")),
                    baseFee=quantity(h.get("baseFeePerGas", "0x0")) if tag != "latest"
                    else quantity(h.get("baseFeePerGas")), gasLimit=quantity(h.get("gasLimit")))

    def _read_many(self, method, params, lane, *, strict=False):
        """Validate all response IDs. An individual EVM revert affects only that view."""
        require(method in ("eth_getBlockByNumber", "eth_call") and 0 < len(params) <= 100, "bad_batch")
        batch = [dict(jsonrpc="2.0", id=next(self.ids), method=method, params=p) for p in params]
        order = {item["id"]: i for i, item in enumerate(batch)}
        for attempt in range(self.attempts):
            self.requests += 1
            self.counts[method] += len(batch)
            self.calls[lane] += len(batch)
            self.batches += 1
            try:
                reply = self.exchange(batch)
                if isinstance(reply, dict) and "error" in reply:
                    unpack(reply, method, reply.get("id"))
                require(isinstance(reply, list) and len(reply) == len(batch), "bad_batch")
                seen = set()
                out = [None] * len(batch)
                for row in reply:
                    require(isinstance(row, dict) and type(row.get("id")) is int and
                            row["id"] in order and row["id"] not in seen, "bad_batch")
                    k = row["id"]
                    seen.add(k)
                    try:
                        out[order[k]] = unpack(row, method, k)
                    except Failure as ex:
                        revert = ex.reason == "revert" or ex.reason in REVERTS.values()
                        missing = ex.reason == "range_limit" or (
                            ex.reason == "null" and attempt + 1 == self.attempts)
                        if method != "eth_call" or not (revert or (missing and not strict)):
                            raise
                        self.errors[ex.reason] += 1
                return out
            except (OSError, http.client.HTTPException):
                self.close()
                reason = "transport"
            except Failure as err:
                reason = err.reason
            self.errors[reason] += 1
            if reason not in TRANSIENT or attempt + 1 == self.attempts:
                raise Failure(reason) from None
            if reason == "state_unavailable":
                self.close()
            self.pause((1 if reason == "rate_limit" else .25) * 2**attempt)
        raise Failure("invalid_attempts")

    def headers(self, blocks):
        heights = sorted(set(blocks))
        out = {}
        for i in range(0, len(heights), 100):
            group = heights[i:i+100]
            reply = self._read_many("eth_getBlockByNumber", [[hex(n), False] for n in group], "event_clock")
            for n, row in zip(group, reply, strict=True):
                out[n] = self.parse_header(row, hex(n))
        return out

    def views(self, calls, block, lane, *, strict=False):
        """In strict batches only an EVM revert may yield an absent result."""
        return self._read_many("eth_call", [[c, block] for c in calls], lane, strict=strict)

    def canonical(self, h):
        require(self.header(h["block"])["hash"] == h["hash"], "reorg")

    def view(self, target, data, types, block="latest"):
        raw = self.call("eth_call", {"to": target, "data": data}, block)
        return result(types, raw)

    @staticmethod
    def aggregate_request(calls):
        rows = [(target, True, unhex(data)) for target, data in calls]
        data = calldata(AGGREGATE, ["(address,bool,bytes)[]"], [rows])
        return {"to": MULTI, "data": data}

    @staticmethod
    def aggregate_results(raw, length):
        outcomes, = result(["(bool,bytes)[]"], raw)
        require(len(outcomes) == length, "bad_multicall")
        return [value if success and value else None for success, value in outcomes]

    def multi(self, calls, block, lane="multicall"):
        if not calls:
            return []
        raw = self.call("eth_call", self.aggregate_request(calls), block, lane=lane)
        return self.aggregate_results(raw, len(calls))

    def logs(self, address, topics, start, end):
        """Half-open failure is never reported as an empty successful range."""
        query = {"address": address, "fromBlock": hex(start), "toBlock": hex(end), "topics": topics}
        try:
            rows = self.call("eth_getLogs", query, lane="logs")
            require(isinstance(rows, list), "bad_logs")
            if len(rows) >= 10_000 and start < end:
                raise Failure("range_limit")
        except Failure as exc:
            if start == end or exc.reason not in ("range_limit", "unavailable", "rpc_error"):
                raise
            mid = (start + end) // 2
            return self.logs(address, topics, start, mid) + self.logs(address, topics, mid + 1, end)
        for log in rows:
            require(isinstance(log, dict) and not log.get("removed") and
                    start <= quantity(log.get("blockNumber")) <= end and
                    log.get("address", "").lower() in ([address] if isinstance(address, str) else address),
                    "bad_log")
            for key in ("transactionHash", "blockHash"):
                unhex(log.get(key), 32)
            quantity(log.get("logIndex"))
        return rows

    def arm(self, origin):
        self.armed = False
        require(self.local and self.call("web3_clientVersion").lower().startswith("anvil/"), "fork_required")
        info = self.call("anvil_nodeInfo")
        fork = info.get("forkConfig") or {}
        require(info["environment"]["chainId"] == CHAIN and loopback(fork.get("forkUrl")) and
                fork.get("forkBlockNumber") == origin["block"], "fork_mismatch")
        self.canonical(origin)
        self.armed = True

    def metrics(self):
        return dict(methods=dict(self.counts), errors=dict(self.errors), lanes=dict(self.calls),
                    batches=self.batches, requests=self.requests)
