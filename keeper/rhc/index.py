"""Port discovery, receipts and deposit changes. Keep each consumer's own database."""
import json
import sqlite3

from eth_utils import keccak

from .order import SPEC, USDG, clone_runtime, normalize, port_of, slice_amounts, spec_call, unpack_order, wire
from .rpc import Failure, calldata, hx, quantity, require, result, unhex
from .status import decode_status, public_status
from .storage import encode_json


def topic(signature):
    return hx(keccak(text=signature))


ANNOUNCED = topic(f"PortAnnounced(address,bytes32,{SPEC})")
ACTIVATED = topic(f"PortActivated(address,bytes32,{SPEC},uint128,uint256)")
TRANSFER = topic("Transfer(address,address,uint256)")
CLONE_EVENTS = {
    topic("Burst(uint8,uint256,uint256[],address,uint256)"): "Burst",
    topic("Cancelled(uint8,uint256,address,uint256)"): "Cancelled",
    topic("Refunded(uint8,uint256,address,uint256)"): "Refunded",
    topic("Swept(address,address,uint256)"): "Swept",
}


def indexed_address(field):
    return result(["address"], field)[0]


def decode_origin(d, log):
    signature, dest, salt = log["topics"]
    announced = signature == ANNOUNCED
    require((announced and log["address"].lower() == d.registry) or
            (signature == ACTIVATED and log["address"].lower() == d.factory), "wrong_emitter")
    values = result([SPEC] if announced else [SPEC, "uint128", "uint256"], log["data"])
    spec = unpack_order(values[0])
    port = indexed_address(dest)
    predicted = port_of(d.factory, d.impl, spec)
    require(predicted["port"] == port and predicted["salt"] == salt.lower(), "wrong_port")
    body = dict(spec=wire(spec), salt=salt)
    if not announced:
        require(spec["minDepositTotal"] <= values[1] + spec["feeBudgetTotal"] <= spec["maxDepositTotal"],
                "invalid_principal")
        body.update(activePrincipal=str(values[1]), excessRefunded=str(values[2]))
    return port, "PortAnnounced" if announced else "PortActivated", body


def decode_clone(spec, log):
    t = log["topics"]
    name = CLONE_EVENTS[t[0]]
    if name == "Burst":
        n, = result(["uint8"], t[1])
        amount, outputs, fee = result(["uint256", "uint256[]", "uint256"], log["data"])
        require(len(t) == 3 and 1 <= n <= spec["slices"] and len(outputs) == len(spec["legs"]) and
                fee == spec["execFeePerSlice"], "bad_burst")
        return name, dict(slice=n, sliceUsdg=str(amount), amountsOut=list(map(str, outputs)),
                          keeper=indexed_address(t[2]), keeperFee=str(fee))
    if name == "Swept":
        require(len(t) == 3 and indexed_address(t[2]) == spec["refundTo"], "wrong_recipient")
        return name, dict(token=indexed_address(t[1]), refundTo=spec["refundTo"],
                          amount=str(result(["uint256"], log["data"])[0]))
    done, returned, fee = result(["uint8", "uint256", "uint256"], log["data"])
    require(len(t) == 2 and done < spec["slices"] and fee in (0, spec["cancelOrRefundFee"]), "bad_close")
    return name, dict(done=done, returnedToRefundTo=str(returned), callerFee=str(fee),
                      caller=indexed_address(t[1]))


def check_fill(spec, principal, burst):
    amount, _, _, floors = slice_amounts(spec, principal, burst["slice"] - 1)
    require(int(burst["sliceUsdg"]) == amount and
            all(int(got) >= need for got, need in zip(burst["amountsOut"], floors, strict=True)), "wrong_fill")


def announcement(rpc, d, port, head):
    dst = "0x" + port[2:].rjust(64, "0")
    for log in rpc.logs(d.registry, [ANNOUNCED, dst], d.start, head["block"]):
        found, _, _ = decode_origin(d, log)
        require(found == port and rpc.header(quantity(log["blockNumber"]))["hash"] == log["blockHash"], "reorg")
        return log["transactionHash"]
    return None


class PortIndex:
    def __init__(self, path, deployment):
        self.d = deployment
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        require(not tables or "rhc_identity" in tables, "foreign_database")
        if tables:
            ident = self.db.execute("SELECT id FROM rhc_identity").fetchone()
            require(ident and ident[0] == deployment.id, "foreign_database")
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS rhc_identity(id TEXT PRIMARY KEY);
          CREATE TABLE IF NOT EXISTS checkpoint(lo INTEGER, block INTEGER PRIMARY KEY, hash TEXT,
              timestamp INTEGER, events INTEGER, deposits INTEGER);
          CREATE TABLE IF NOT EXISTS event(block INTEGER, hash TEXT, tx TEXT, idx INTEGER, port TEXT,
              name TEXT, data BLOB, PRIMARY KEY(block,idx));
          CREATE INDEX IF NOT EXISTS by_port ON event(port,name,block);
          CREATE TABLE IF NOT EXISTS orders(port TEXT PRIMARY KEY,spec BLOB,queued INTEGER DEFAULT 1,
              observed INTEGER,state INTEGER,balance TEXT,view BLOB,lastSeen INTEGER,unknown INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS rotation(id INTEGER PRIMARY KEY,last TEXT);
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO rhc_identity VALUES(?)", (deployment.id,))
            # A previously saved closed view can predate validation of the close log.
            self.db.execute("""UPDATE orders SET queued=1 WHERE state IN (3,4) AND NOT EXISTS (
                SELECT 1 FROM event WHERE event.port=orders.port AND
                name=CASE orders.state WHEN 3 THEN 'Cancelled' ELSE 'Refunded' END)""")

    def rewind(self, rpc, head):
        height = self.d.start - 1
        for row in self.db.execute("SELECT block,hash FROM checkpoint WHERE block<=? ORDER BY block DESC",
                                   (head["block"],)):
            if rpc.header(row["block"])["hash"] == row["hash"]:
                height = row["block"]
                break
        self._discard_after(height)
        return height

    def _count_event(self, block, delta):
        """A newly identified clone can have events in a range already scanned."""
        cursor = self.db.execute("""UPDATE checkpoint SET events=events+? WHERE lo<=? AND
            block=(SELECT min(block) FROM checkpoint WHERE block>=?)""", (delta, block, block))
        require(cursor.rowcount == 1, "checkpoint_gap")

    def _discard_after(self, height):
        if self.db.execute("SELECT 1 FROM checkpoint WHERE block>?", (height,)).fetchone():
            with self.db:
                self.db.execute("DELETE FROM checkpoint WHERE block>?", (height,))
                self.db.execute("DELETE FROM event WHERE block>?", (height,))
                self.db.execute("""DELETE FROM orders WHERE NOT EXISTS (SELECT 1 FROM event
                    WHERE event.port=orders.port AND name IN ('PortAnnounced','PortActivated'))""")
                # If the branch lost its only source for a spec, the older clone
                # logs can only be attributed again after rediscovering the order.
                for block, count in self.db.execute("""SELECT block,count(*) FROM event
                        WHERE port NOT IN (SELECT port FROM orders) GROUP BY block"""):
                    self._count_event(block, -count)
                self.db.execute("DELETE FROM event WHERE port NOT IN (SELECT port FROM orders)")
                self.db.execute("""UPDATE orders SET queued=1,unknown=1,
                    lastSeen=(SELECT max(block) FROM event WHERE event.port=orders.port)""")
                self.db.execute("""UPDATE orders SET observed=NULL,state=NULL,view=NULL,balance=NULL
                    WHERE observed>?""", (height,))

    def scan(self, rpc, head):
        require(head["block"] >= self.d.start, "wrong_start")
        height = self.rewind(rpc, head)
        for low in range(height + 1, head["block"] + 1, 8000):
            high = min(head["block"], low + 7999)
            tip = head if high == head["block"] else rpc.header(high)
            self._range(rpc, tip, low, head)
        if height == head["block"]:
            rpc.canonical(head)

    def _range(self, rpc, h, low, head):
        high, d = h["block"], self.d
        seen, events, verified = {}, [], {}
        blocks, positions = {}, set()

        def locate(log, start=low, end=high):
            block, idx = quantity(log["blockNumber"]), quantity(log["logIndex"])
            require(start <= block <= end and not log.get("removed") and
                    (block, idx) not in positions, "bad_log")
            if block < low:
                require(not self.db.execute("SELECT 1 FROM event WHERE block=? AND idx=?",
                                            (block, idx)).fetchone(), "bad_log")
            require(blocks.setdefault(block, log["blockHash"]) == log["blockHash"], "reorg")
            positions.add((block, idx))
            return block, idx

        def add(log, port, name, body, start=low, end=high):
            block, idx = locate(log, start, end)
            events.append((block, log["blockHash"], log["transactionHash"], idx, port, name, encode_json(body)))

        def verify(port, *, allow_empty=False):
            if port not in verified:
                if port in seen:
                    spec = normalize(seen[port])
                else:
                    row = self.db.execute("SELECT spec FROM orders WHERE port=?", (port,)).fetchone()
                    require(row, "unknown_port")
                    spec = normalize(json.loads(row[0]))
                predicted = port_of(d.factory, d.impl, spec)
                require(predicted["port"] == port, "wrong_port")
                # The runtime and initialized salt never change. Read them at the pinned
                # scan head, independently of the provider's historical state window.
                tag = hex(head["block"])
                runtime = unhex(rpc.call("eth_getCode", port, tag))
                if not runtime and allow_empty:
                    return None
                require(runtime == clone_runtime(d.impl), "wrong_clone")
                salt, = rpc.view(port, calldata("salt()"), ["bytes32"], tag)
                require(hx(salt) == predicted["salt"], "wrong_salt")
                verified[port] = spec
            return verified[port]

        def clone_events(group, start, end):
            for log in rpc.logs(group, [list(CLONE_EVENTS)], start, end):
                port = log["address"].lower()
                require(port in group, "wrong_emitter")
                name, body = decode_clone(verify(port), log)
                add(log, port, name, body, start, end)

        for log in rpc.logs([d.registry, d.factory], [[ANNOUNCED, ACTIVATED]], low, high):
            port, name, body = decode_origin(d, log)
            seen[port] = body["spec"]
            add(log, port, name, body)
            if name == "PortActivated":
                verify(port)
        # A newly discovered order is always queued, even if its deposit predates the announcement.
        # Index only transfers to known ports here. The market collector owns the full USDG tape.
        touched = set()
        deposits = 0
        known = {r[0] for r in self.db.execute("SELECT port FROM orders")}
        destinations = sorted(known.union(seen))
        for i in range(0, len(destinations), 500):
            group = destinations[i:i + 500]
            # Cancel, refund and sweep can deploy a clone without publishing its
            # spec. Look back only once, for newly identified, deployed ports.
            if low > d.start:
                late = [p for p in group if p not in known and verify(p, allow_empty=True)]
                if late:
                    targets = ["0x" + addr[2:].rjust(64, "0") for addr in late]
                    for log in rpc.logs([d.registry, d.factory], [[ANNOUNCED, ACTIVATED], targets],
                                        d.start, low - 1):
                        port, name, body = decode_origin(d, log)
                        require(port in late and seen[port] == body["spec"], "wrong_port")
                        add(log, port, name, body, d.start, low - 1)
                    clone_events(late, d.start, low - 1)
            recipients = ["0x" + addr[2:].rjust(64, "0") for addr in group]
            for row in rpc.logs(USDG, [TRANSFER, None, recipients], low, high):
                topics = row["topics"]
                require(len(topics) == 3 and topics[0] == TRANSFER and topics[2] in recipients,
                        "wrong_deposit")
                locate(row)
                touched.add(indexed_address(topics[2]))
                deposits += 1
            clone_events(group, low, high)
        for block, digest in blocks.items():
            require(rpc.header(block)["hash"] == digest, "reorg")
        if low > d.start:
            previous = self.db.execute("SELECT hash FROM checkpoint WHERE block=?", (low - 1,)).fetchone()
            require(previous and rpc.header(low - 1)["hash"] == previous[0], "reorg")
        else:
            require(rpc.header(d.start)["hash"] == d.data["startHash"], "wrong_start")
        if high != head["block"]:
            rpc.canonical(h)
        rpc.canonical(head)
        self._check_sequence(events, verified)
        with self.db:
            self.db.executemany("INSERT INTO event VALUES(?,?,?,?,?,?,?)", events)
            self.db.executemany("INSERT OR IGNORE INTO orders(port,spec,lastSeen) VALUES(?,?,?)",
                                [(p, encode_json(spec), high) for p, spec in seen.items()])
            touched.update(e[4] for e in events)
            self.db.executemany("UPDATE orders SET queued=1,lastSeen=? WHERE port=?", [(high, p) for p in touched])
            count = len(events)
            for event in events:
                if event[0] < low:
                    self._count_event(event[0], 1)
                    count -= 1
            self.db.execute("INSERT INTO checkpoint VALUES(?,?,?,?,?,?)",
                            (low, high, h["hash"], h["timestamp"], count, deposits))

    def _check_sequence(self, events, verified):
        """Merge the two log queries by block/log index. Only bursts advance done."""
        changed = {}
        for _, _, _, _, port, name, data in sorted(events, key=lambda e: (e[0], e[3])):
            if name not in ("PortAnnounced", "Swept"):
                changed.setdefault(port, []).append((name, data))
        for port, new in changed.items():
            prior = list(self.db.execute("""SELECT name,data FROM event WHERE port=?
                AND name NOT IN ('PortAnnounced','Swept') ORDER BY block,idx""", (port,)))
            principal = done = 0
            closed = False
            for name, raw in prior + new:
                body = json.loads(raw)
                require(not closed, "event_after_close")
                if name == "PortActivated":
                    require(not principal, "duplicate_activation")
                    principal = int(body["activePrincipal"])
                elif ((name == "Burst" and (not principal or body["slice"] != done + 1)) or
                      (name != "Burst" and body["done"] != done)):
                    self._retry_gaps([port])
                    raise Failure("burst_gap")
                elif name == "Burst":
                    check_fill(verified[port], principal, body)
                    done += 1
                    closed = done == verified[port]["slices"]
                else:
                    closed = True

    def _matches(self, port, row, height):
        """Compare a Lens observation to its own prefix, including pre-activation closes."""
        activation, count, close, swept = self.db.execute("""SELECT
            max(CASE WHEN name='PortActivated' THEN data END), count(CASE WHEN name='Burst' THEN 1 END),
            max(CASE WHEN name IN ('Cancelled','Refunded') THEN name END), max(name='Swept')
            FROM event WHERE port=? AND block<=? AND name!='PortAnnounced'""", (port, height)).fetchone()
        principal = int(json.loads(activation)["activePrincipal"]) if activation else 0
        # A clone initialized as IDLE can only exist after a sweep or close.
        return (principal == int(row["activePrincipal"]) and count == row["done"] and
                close == {3: "Cancelled", 4: "Refunded"}.get(row["status"]) and
                bool(activation or close or swept) == row["deployed"])

    def _retry_gaps(self, ports):
        """An omission may only become visible at refresh or in the next range.

        Keep the latest consistent observation. If a scan stopped before refresh,
        include the last event's own block because two fills may share that block.
        """
        boundaries = []
        for port in ports:
            saved = self.db.execute("SELECT observed,view FROM orders WHERE port=?", (port,)).fetchone()
            if not saved:  # an invalid first range has not been committed
                continue
            first, last = self.db.execute("""SELECT min(block),
                max(CASE WHEN name IN ('PortActivated','Burst') THEN block END) FROM event
                WHERE port=?""", (port,)).fetchone()
            through = (last or first or self.d.start) - 1
            observed, view = saved
            if view and self._matches(port, json.loads(view), observed):
                through = max(through, observed)
            boundaries.append(through)
        if not boundaries:
            return
        checkpoint = self.db.execute("SELECT max(block) FROM checkpoint WHERE block<=?", (min(boundaries),))
        self._discard_after(checkpoint.fetchone()[0] or self.d.start - 1)

    def refresh(self, rpc, head, *, rotation=200, hold=None):
        """Refresh all funded, activated and touched orders plus rotating empty ports."""
        hold = hold or {}
        fixed = list(self.db.execute("""SELECT * FROM orders WHERE queued OR state=1 OR
                                (state=0 AND balance!='0') OR unknown"""))
        pointer = self.db.execute("SELECT last FROM rotation WHERE id=1").fetchone()
        rotating = list(self.db.execute("""SELECT * FROM orders WHERE state=0 AND balance='0' AND
                         queued=0 AND unknown=0 ORDER BY port<=?,port LIMIT ?""",
                                        (pointer[0] if pointer else "", rotation)))
        selected = []
        for r in fixed + rotating:
            p, s = r["port"], normalize(json.loads(r["spec"]))
            if r["queued"] or r["unknown"] or not hold.get(p) or s["deadline"] <= head["timestamp"]:
                selected.append((p, s))
        updates, missing, gaps = [], [], []
        for i in range(0, len(selected), 40):
            group = selected[i:i + 40]
            calls = [(self.d.lens, spec_call("getPortStatus", s)) for _, s in group]
            values = rpc.multi(calls, hex(head["block"]), "port_status")
            for (p, s), raw in zip(group, values, strict=True):
                if not raw:
                    missing.append(p)
                    continue
                try:
                    row = decode_status(self.d, s, raw, head)
                    require(row["port"] == p, "port_mismatch")
                    if not self._matches(p, row, head["block"]):
                        gaps.append(p)
                        continue
                    updates.append((p, s, row))
                except Failure:
                    missing.append(p)
        rpc.canonical(head)
        if gaps:
            self._retry_gaps(gaps)
            raise Failure("missing_port_logs")
        with self.db:
            if rotating:
                self.db.execute("INSERT OR REPLACE INTO rotation VALUES(1,?)", (rotating[-1]["port"],))
            self.db.executemany("""UPDATE orders SET queued=0,unknown=0,observed=?,state=?,balance=?,view=?
                WHERE port=?""", [(head["block"], r["status"], str(r["usdgBalance"]),
                                    encode_json(public_status(s, r, head)), p) for p, s, r in updates])
            self.db.executemany("UPDATE orders SET unknown=1 WHERE port=?", [(p,) for p in missing])
        return updates, missing

    def watching(self):
        for row in self.db.execute("SELECT port,spec FROM orders WHERE state IS NULL OR state<2 OR queued OR unknown"):
            yield row["port"], normalize(json.loads(row["spec"]))

    def events(self, port):
        return [dict(block=r["block"], blockHash=r["hash"], transactionHash=r["tx"], logIndex=r["idx"],
                     name=r["name"], **json.loads(r["data"])) for r in self.db.execute(
            "SELECT * FROM event WHERE port=? ORDER BY block,idx", (port,))]

    def display(self, limit=200):
        rows = []
        for item in self.db.execute("SELECT * FROM orders"):
            if item["view"] and not item["unknown"] and not item["queued"]:
                row = json.loads(item["view"])
            else:
                row = dict(port=item["port"], spec=json.loads(item["spec"]), state="UNKNOWN", status=None,
                           observed=None, usdgBalance=None)
            rank = {1: 0, 0: 1, None: 2}.get(row["status"], 4)
            if row["state"] == "EXPIRED":
                rank = 3 if row["usdgBalance"] != "0" else 4
            rows.append(((rank, int(row["spec"]["deadline"]) if rank < 2 else 0, -item["lastSeen"], row["port"]), row))
        selected = [r for _, r in sorted(rows, key=lambda x: x[0])[:limit]]
        for row in selected:
            row["events"] = self.events(row["port"])
        return dict(totalPorts=len(rows), ports=selected)
