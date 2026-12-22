"""Independent index, price and transaction loops for Robinhood Chain ports."""
import signal
import threading
import time

from .actions import Job, action, prepare
from .index import PortIndex
from .order import ZERO
from .pools import REFERENCE, near, path, watch_prices
from .rpc import CHAIN, Failure, Rpc, require
from .runtime import arguments, cli, emit, periodic, session
from .storage import atomic

BACKOFF = {"gas_cap", "gas_limit", "needs_replacement", "transport", "unavailable", "null", "rate_limit",
           "state_unavailable",
           "rpc_error", "bad_response", "http_error"}


class Delays:
    def __init__(self):
        self.items = {}

    def record(self, key, reason, now):
        if reason in BACKOFF:
            previous, count, _ = self.items.get(key, (None, 0, 0))
            count = count + 1 if reason == previous else 1
            self.items[key] = (reason, count, now + min(120, 5 * 2**min(5, count - 1)))
        else:
            self.items.pop(key, None)

    def ready(self, key, now):
        return now >= self.items.get(key, (None, 0, 0))[2]


class Keeper:
    def __init__(self, args, d, tx_rpc, sender, *, rpc_factory=Rpc):
        self.args, self.d, self.sender, self.tx_rpc = args, d, sender, tx_rpc
        self.price_rpc = rpc_factory(args.rpc, attempts=2, timeout=4)
        self.index_rpc = rpc_factory(args.rpc)
        self.stop, self.work, self.available = threading.Event(), threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.rows, self.pools, self.holds, self.extra = {}, set(), {}, {}
        self.jobs, self.reasons = {}, {}
        self.delay = Delays()
        self.watch_count = 0
        self.last = {}
        self.token = ZERO
        self.index = None

    def observe(self):
        if self.index is None:
            self.index = PortIndex(self.args.state / "ports.sqlite", self.d)
        rpc = self.index_rpc
        require(rpc.number("eth_chainId") == CHAIN, "wrong_chain_or_version")
        h = rpc.header()
        self.index.scan(rpc, h)
        token = self.d.links(rpc, hex(h["block"]))["token"]
        now = time.monotonic()
        self.holds = {p: until for p, until in self.holds.items() if until > now and token == self.token}
        self.token = token
        updates, missing = self.index.refresh(rpc, h, hold=self.holds)
        watch = dict(self.index.watching())
        pools = {p for s in watch.values() if s["deadline"] > h["timestamp"]
                 for leg in s["legs"] for p in path(leg)}
        by_port = {}
        for port, s, row in updates:
            if row["state"] == "LATCH_MISSING":
                self.holds[port] = now + 60
            else:
                self.holds.pop(port, None)
            if row["status"] < 2:
                by_port[port] = (s, row)
        with self.lock:
            self.rows = {p: pair for p, pair in self.rows.items() if p in watch and p not in missing}
            self.rows.update(by_port)
            self.pools = pools
            self.last = dict(head=h, tracked=len(watch), missing=missing, token=token)
        self.available.set()
        emit(event="index", block=h["block"], tracked=len(watch), checked=len(updates),
             unknown=len(missing), pools=len(pools))

    def watch(self):
        start = time.monotonic()
        with self.lock:
            pools = self.pools
        evm_block, now, prices = watch_prices(self.price_rpc, sorted(pools, key=lambda p: p.id))
        self.watch_count += 1
        # On Robinhood Chain block.number is the L1 height. It is not a log cursor.
        emit(event="prices", evmBlock=evm_block, timestamp=now, startMs=round(start * 1000), pools=len(prices),
             missing=sum(v is None for v in prices.values()), cycle=self.watch_count,
             slots={pool.id: str(value) if value else None for pool, value in prices.items()})
        jobs, reasons = {}, {}
        with self.lock:
            rows, token = self.rows.copy(), self.token
        for port, (spec, row) in rows.items():
            if row["status"] >= 2:
                continue
            if now >= spec["deadline"]:
                if not row["closeFee"] or not row["usdgBalance"]:
                    reasons[port] = "no_reward" if row["usdgBalance"] else "empty"
                    continue
                kind = "refund"
            else:
                kind = action(row, spec, now)
                if kind is None:
                    reasons[port] = row["state"]
                    continue
                if kind == "activate" and not row["latchSatisfied"]:
                    reasons[port] = "token_unset" if token == ZERO else "latch_balance"
                    continue
                if not row["caps"]:
                    reasons[port] = "NotDue"
                    continue
                extra = start >= self.extra.get(port, 0)
                hit = near(spec["legs"], row["caps"], prices, check_variable=extra)
                if extra and hit is not None:
                    self.extra[port] = start + 60
                if hit is not True:
                    reasons[port] = "price_unknown" if hit is None else "above_target"
                    continue
            if not prices.get(REFERENCE):
                reasons[port] = "cost_unknown"
                continue
            jobs[port] = Job(kind, port, spec, row["done"])
            reasons[port] = "checking"
        self.extra = {p: when for p, when in self.extra.items() if p in rows}
        with self.lock:
            self.jobs, self.reasons = jobs, reasons
            self.work.set()
        self.status()

    def status(self):
        with self.status_lock:
            self.write_status()

    def write_status(self):
        with self.lock:
            status = dict(self.last, deploymentId=self.d.id, chainId=CHAIN, sendEnabled=bool(self.sender),
                          prices=self.watch_count, reasons=self.reasons.copy(),
                          rpc=dict(index=self.index_rpc.metrics(), watch=self.price_rpc.metrics(),
                                   tx=self.tx_rpc.metrics()))
        if self.sender:
            j = self.sender.j
            stamp = status.get("head", {}).get("timestamp")
            pending = j.pending
            status.update(budget=j.usage(stamp) if stamp is not None else None, blocked=j.blocked,
                          pending=public_pending(pending))
        atomic(self.args.state / "status.json", status, durable=False)

    def transmit(self):
        if self.sender:
            before = self.sender.j.pending
            self.sender.advance()
            if before:
                self.status()
            if self.sender.j.pending:
                return
        with self.lock:
            jobs = list(self.jobs.values())
            self.jobs = {}
            self.work.clear()
        jobs.sort(key=lambda j: (j.kind != "refund", j.spec["deadline"], j.port))
        for i, job in enumerate(jobs):
            key = (job.port, job.kind, job.done)
            if not self.delay.ready(key, time.monotonic()):
                with self.lock:
                    self.reasons[job.port] = self.delay.items[key][0]
                continue
            try:
                if self.sender:
                    code, _ = self.sender.submit(job)
                else:
                    prepare(self.tx_rpc, self.d, self.d.owner, job)
                    code = "would_submit"
            except Failure as err:
                code = err.reason
            self.delay.record(key, code, time.monotonic())
            with self.lock:
                self.reasons[job.port] = code
            emit(event="decision", port=job.port, kind=job.kind, done=job.done, reason=code,
                 backoff=key in self.delay.items)
            if self.sender and self.sender.j.pending:
                with self.lock:
                    if not self.work.is_set():
                        self.jobs = {k.port: k for k in jobs[i+1:]}
                break
        if jobs:
            self.status()

    def consume(self):
        failures = 0
        while not self.stop.is_set():
            if self.sender and self.sender.j.pending:
                self.stop.wait(.3)
            elif not self.jobs:
                self.work.wait(2)
            if self.stop.is_set():
                break
            try:
                self.transmit()
                failures = 0
            except Exception as exc:
                reason = exc.reason if isinstance(exc, Failure) else "unavailable"
                failures = min(5, failures + 1) if reason in BACKOFF else 1
                pause = 2 ** (failures - 1)
                emit(event="sender_error", reason=reason, retrySec=pause)
                self.stop.wait(pause)

    def run(self):
        def loop(fn, interval, lane):
            periodic(fn, interval, self.stop, lambda reason: emit(event=lane + "_error", reason=reason))

        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        index = threading.Thread(target=loop, args=(self.observe, self.args.period, "index"), daemon=True)
        tx = threading.Thread(target=self.consume, daemon=True)
        index.start()
        tx.start()
        while not self.available.wait(.25):
            if self.stop.is_set():
                return
        # Give the independent index a small lead. A slow index never stalls price reads.
        self.stop.wait(.25)
        loop(self.watch, self.args.period, "price")
        self.work.set()
        tx.join(12)
        index.join(12)
        emit("metrics", index=self.index_rpc.metrics(), watch=self.price_rpc.metrics(), tx=self.tx_rpc.metrics())


def public_pending(entry):
    if not entry:
        return None
    attempt = entry["attempts"][-1]
    return dict(port=entry["port"], kind="cleanup" if attempt["cleanup"] else entry["kind"],
                txHash=attempt["hash"], submitted=attempt["accepted"])


def main():
    parser = arguments("keeper")
    parser.add_argument("command", choices=["once", "run"])
    parser.add_argument("--period", type=float, default=5)
    args = parser.parse_args()
    require(5 <= args.period <= 10, "invalid_interval")
    with session(args, "keeper", emit) as (d, rpc, sender):
        keeper = Keeper(args, d, rpc, sender)
        if args.command == "once":
            keeper.observe()
            keeper.watch()
            keeper.transmit()
            keeper.status()
        else:
            keeper.run()


if __name__ == "__main__":
    cli(main)
