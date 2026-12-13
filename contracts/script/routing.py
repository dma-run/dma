"""RPC endpoint selection and independent process budgets."""
from collections import Counter, deque
from contextlib import contextmanager
from hashlib import sha256
import os
import threading
import time

from rpc import (
    FALLBACK_RPC, PUBLIC_RPC, READ_METHODS, Rpc, RpcError, record_rpc, free_log_range, is_loopback, upstream, utc,
)

LIMITS = {"pipeline": (30, 240), "keeper:observation": (8, 48),
          "keeper:submission": (4, 48), "relay": (6, 60)}


class Rate:
    def __init__(self, maximum, clock=time.monotonic, sleep=time.sleep):
        self.maximum = maximum
        self.clock = clock
        self.sleep = sleep
        self.times = deque()
        self.lock = threading.Lock()
        self.total = 0

    def admit(self, wait=True, reserved=0, *, deadline=None, consume=True):
        delayed = False
        while True:
            with self.lock:
                now = self.clock()
                if deadline is not None and now >= deadline:
                    raise RpcError("budget", {"code": "budget"})
                while self.times and self.times[0] <= now - 60:
                    self.times.popleft()
                if len(self.times) < self.maximum - reserved:
                    if consume:
                        self.times.append(now)
                        self.total += 1
                    return delayed
                delay = self.times[0] + 60 - now
            if not wait or deadline is not None and now + delay >= deadline:
                raise RpcError("budget", {"code": "budget"})
            self.sleep(max(delay, .001))
            delayed = True


class RoutedRpc(Rpc):
    def __init__(self, role, url=None, *, lane="observation", timeout=12, rates=None):
        self.official = os.environ.get("ELYSIUM_RPC_URL", PUBLIC_RPC)
        self.paid = os.environ.get("ELYSIUM_RPC_FALLBACK")
        self.role = role
        self.lane = lane
        self.timeout = timeout
        self.stats = Counter()
        self.reserve_relay_send = False
        self.rate_loopback = os.environ.get("DMA_TEST_RATE_LOOPBACK") == "1"
        self.rates = rates if rates is not None else {
            key: {name: Rate(limit) for name, limit in zip(("official", "paid", "free"), (*limits, 30), strict=True)}
            for key, limits in LIMITS.items() if key == role or key.startswith(role + ":")
        }
        super().__init__(url or self.official)

    def use(self, lane):
        return RoutedRpc(self.role, self.url, lane=lane, timeout=self.timeout, rates=self.rates)

    def counts(self):
        if self.role == "keeper":
            return {key.split(":")[1]: {name: rate.total for name, rate in rates.items()}
                    for key, rates in self.rates.items()}
        return {name: rate.total for name, rate in self.rates[self.role].items()}

    @contextmanager
    def relay_send_slot(self, deadline):
        """Keep one paid slot for the relay's single processing thread through preflight."""
        if not self.rate_loopback and (is_loopback(self.url) or not self.paid):
            yield False
            return
        delayed = self.rates["relay"]["paid"].admit(deadline=deadline, consume=False)
        self.reserve_relay_send = True
        try:
            yield delayed
        finally:
            self.reserve_relay_send = False

    def admit(self, source, *, sending=False):
        key = f"keeper:{self.lane}" if self.role == "keeper" else self.role
        reserved = 0
        if self.role == "pipeline" and self.lane == "full":
            reserved = 4 if source == "free" else 8
        elif self.reserve_relay_send and source == "paid" and not sending:
            reserved = 1
        self.rates[key][source].admit(wait=self.role != "relay", reserved=reserved)

    def local_request(self, source, methods, request, *, sending=False):
        if source != "loopback":
            self.admit(source, sending=sending)
        started = time.monotonic()
        started_at = utc()
        status = 200
        errors = []
        try:
            return request(errors)
        except (OSError, RpcError, ValueError):
            status = 0
            raise
        finally:
            record_rpc({"methods": methods, "source": f"{self.role}:{self.lane}:{source}", "started": started_at,
                   "pid": os.getpid(),
                   "ms": round((time.monotonic()-started)*1000), "status": status, "errors": errors, "retry": 0})

    def call(self, method, *params, timeout=None):
        if method not in READ_METHODS and method not in ("relayIdentity", "anvil_nodeInfo"):
            raise RpcError(method, {"code": "method blocked"})
        return super().call(method, *params, timeout=timeout or self.timeout)

    def _order(self, items):
        market_log = self.role == "pipeline" and all(row["method"] in (
            "eth_getLogs", "eth_getBlockByNumber", "eth_blockNumber",
        ) for row in items)
        if market_log:
            return ("official", "paid")
        return ("paid", "free", "official") if self.role == "pipeline" else ("paid", "official")

    def _request(self, payload, timeout=None):
        items = payload if isinstance(payload, list) else [payload]
        if is_loopback(self.url):
            request = super()._request
            def read_local(errors):
                response = request(payload, timeout or self.timeout)
                for row in response if isinstance(response,list) else [response]:
                    if isinstance(row,dict) and isinstance(row.get("error"),dict):
                        errors.append(row["error"].get("code"))
                return response
            sources = self._order(items) if self.rate_loopback else ("loopback",)
            for source in sources:
                try:
                    return self.local_request(source, [row["method"] for row in items], read_local)
                except RpcError as exc:
                    if exc.error.get("code") != "budget" or source == sources[-1]:
                        raise
        endpoints = {"official": self.url, "paid": self.paid, "free": FALLBACK_RPC}
        last = RpcError("upstream", {"code": "unavailable"})
        for source in self._order(items):
            url = endpoints[source]
            if not url:
                continue
            if source == "free" and any(row["method"] == "eth_getLogs" and not free_log_range(row) for row in items):
                continue
            try:
                cap = 3 if source == "free" else 20
                found = []
                for start in range(0, len(items), cap):
                    chunk = items[start:start + cap]
                    body = chunk if len(chunk) > 1 else chunk[0]
                    result, _ = upstream(url, body, attempts=2, source=f"{self.role}:{self.lane}:{source}",
                                         deadline=time.monotonic() + (timeout or self.timeout),
                                         before=lambda: self.admit(source), wait_for_quota=self.role != "relay")
                    found.extend(result if isinstance(result, list) else [result])
                self.stats[source] += 1
                return found if isinstance(payload, list) else found[0]
            except RpcError as exc:
                last = exc
                self.stats["failed"] += 1
        raise last


def logs(rpc, address, topics, start, end):
    """Split only range or provider-capacity failures."""
    try:
        result = rpc.call("eth_getLogs", {"address": address, "topics": topics,
                                         "fromBlock": hex(start), "toBlock": hex(end)})
        if len(result) < 10_000:
            return result
    except RpcError as exc:
        code = exc.error.get("code")
        if start == end or code not in (-32005, 35, 413, 504):
            raise
    if start == end:
        raise RpcError("eth_getLogs", {"code": "single block exceeds log capacity"})
    middle = (start + end) // 2
    return logs(rpc, address, topics, start, middle) + logs(rpc, address, topics, middle + 1, end)


class SendRpc:
    """A distinct write destination. The read provider is never used for send fallback."""
    def __init__(self, read, url, *, authorized=False):
        if not is_loopback(url):
            raise RuntimeError("sending requires a loopback endpoint")
        self.rpc = Rpc(url)
        self.read = read
        self.source = "paid" if read.rate_loopback or not is_loopback(read.url) else "loopback"
        if is_loopback(read.url):
            from deploy import check_anvil

            check_anvil(read)
            if url != read.url:
                check_anvil(self.rpc)
        else:
            paid = os.environ.get("ELYSIUM_RPC_FALLBACK")
            if not authorized or not paid:
                raise RuntimeError("sending authorization required")
            identity = self.rpc.call("relayIdentity", timeout=5)
            if (not identity.get("sendEnabled")
                    or identity.get("upstreamHash") != sha256(paid.encode()).hexdigest()):
                raise RuntimeError("sending endpoint mismatch")

    def send(self, raw):
        def send_local(errors):
            try:
                return self.rpc.call("eth_sendRawTransaction", raw, timeout=7)
            except RpcError as exc:
                errors.append(exc.error.get("code"))
                raise
        return self.read.local_request(self.source, ["eth_sendRawTransaction"], send_local, sending=True)
