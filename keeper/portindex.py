"""Persist orders recovered from canonical event logs and refreshed through the lens."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from chain import (
    CHAIN, SPEC, USDC, account, addr, call, calldata, decode_spec, integer, port_address,
    spec_call, topic, unhex, validation_error,
)
from routing import logs

ANNOUNCED = topic(f"PortAnnounced(address,bytes32,{SPEC})")
ACTIVATED = topic(f"PortActivated(address,bytes32,{SPEC},uint256)")
TRANSFER = topic("Transfer(address,address,uint256)")
LOOKBACK = 300
TERMINAL = (3, 4, 5)


@dataclass(frozen=True)
class Deployment:
    digest: str
    factory: str
    registry: str
    lens: str
    impl: str
    hashes: dict
    block: int

    @classmethod
    def load(cls, path):
        raw = Path(path).read_bytes()
        doc = json.loads(raw)
        if doc["chainId"] != CHAIN:
            raise ValueError("unexpected deployment chain")
        addresses = doc["addresses"]
        return cls(sha256(raw).hexdigest(),
                   *(addr(addresses[key]) for key in ("PortFactory", "PortRegistry", "PortLens", "Port")),
                   doc["runtimeSha256"],
                   min(tx["block"] for tx in doc["transactions"].values()))

    def verify(self, rpc):
        if rpc.number("eth_chainId") != CHAIN:
            raise ValueError("unexpected chain")
        for key, address in (("PortFactory", self.factory), ("PortRegistry", self.registry),
                             ("PortLens", self.lens), ("Port", self.impl)):
            code = unhex(rpc.call("eth_getCode", address, "latest"))
            if not code or sha256(code).hexdigest() != self.hashes[key]:
                raise ValueError("deployed code does not match the deployment")

    def state(self, rpc, block):
        data = call(rpc, self.lens, calldata("getFactoryState()"), block)
        return {
            "address": self.factory, "registry": self.registry, "lens": self.lens, "impl": self.impl,
            "token": account(data, 0), "tokenSetter": account(data, 1),
            "latchThreshold": str(integer(data, 2)), "usdc": account(data, 4), "poolManager": account(data, 5),
        }


def snapshot(rpc, deployment, spec, block="latest"):
    data = call(rpc, deployment.lens, spec_call("getPortStatus", spec), block)
    return {
        "port": account(data, 0), "deployed": bool(integer(data, 3)), "status": integer(data, 4),
        "state": integer(data, 5), "done": integer(data, 6), "slices": integer(data, 7),
        "usdcBalance": integer(data, 8), "lastBurstAt": integer(data, 11),
        "nextDueAt": integer(data, 12), "deadline": integer(data, 13), "specValid": bool(integer(data, 14)),
        "latchRequired": bool(integer(data, 15)), "latchSatisfied": bool(integer(data, 16)),
        "recipient": spec["recipient"], "refundTo": spec["refundTo"],
    }


def batch_snapshot(rpc, deployment, rows, block):
    accounts = [row["port"] for row in rows]
    if not accounts:
        return []
    request = calldata("getPortsBatch(address[])", 32, len(accounts), *accounts)
    data = call(rpc, deployment.lens, request, block)
    if integer(data, 0) != 32 or integer(data, 1) != len(accounts):
        raise ValueError("port batch count mismatch")
    output = []
    for i, row in enumerate(rows):
        spec = row["spec"]
        result = data[64 + i * 352:]
        if account(result, 0) != row["port"]:
            raise ValueError("port batch order mismatch")
        deployed, status = bool(integer(result, 1)), integer(result, 2)
        balance = integer(result, 5)
        spec_valid = validation_error(spec) is None
        if status > 4 or status and not deployed:
            raise ValueError("unknown port status")
        state = status + 1 if status else int(
            spec_valid and balance >= spec["principalTotal"] + spec["feeBudgetTotal"]
        )
        output.append({
            "port": row["port"], "deployed": deployed, "status": status, "state": state,
            "done": integer(result, 3), "slices": spec["slices"], "usdcBalance": balance,
            "nextDueAt": integer(result, 6), "deadline": spec["deadline"], "lastBurstAt": integer(result, 8),
            "recipient": spec["recipient"], "refundTo": spec["refundTo"], "specValid": spec_valid,
        })
    return output


class PortIndex:
    def __init__(self, path, deployment):
        self.deployment = deployment
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS event (
              tx TEXT, idx INTEGER, block INTEGER, port TEXT, action TEXT, spec TEXT,
              PRIMARY KEY(tx, idx)
          );
          CREATE INDEX IF NOT EXISTS event_height ON event(block);
          CREATE INDEX IF NOT EXISTS event_port ON event(port,action,block);
          CREATE TABLE IF NOT EXISTS ports (
              port TEXT PRIMARY KEY, spec TEXT, latest INTEGER, state INTEGER, observed INTEGER,
              terminal_since INTEGER, sleeping INTEGER DEFAULT 0, snapshot TEXT, queued INTEGER DEFAULT 0,
              deadline_key TEXT DEFAULT ''
          );
          CREATE INDEX IF NOT EXISTS port_state ON ports(state,sleeping,queued);
        """)
        if self.meta("deployment") not in (None, deployment.digest):
            raise ValueError("port index belongs to a different deployment")
        with self.db:
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(ports)")}
            if "deadline_key" not in columns:
                self.db.execute("ALTER TABLE ports ADD COLUMN deadline_key TEXT DEFAULT ''")
                self.db.executemany("UPDATE ports SET deadline_key=? WHERE port=?",
                                    ((f"{json.loads(r['spec'])['deadline']:020d}", r["port"])
                                     for r in self.db.execute("SELECT port,spec FROM ports").fetchall()))
            self._meta("deployment", deployment.digest)

    def meta(self, key, default=None):
        value = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return value[0] if value else default

    def _meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (key, str(value)))

    def announced(self, port):
        row = self.db.execute(
            "SELECT tx FROM event WHERE port=? AND action='announce' ORDER BY block,idx LIMIT 1", (port,)
        ).fetchone()
        return row[0] if row else None

    def total(self):
        return self.db.execute("SELECT count(*) FROM ports").fetchone()[0]

    def _decode(self, row):
        t = row["topics"]
        data = unhex(row["data"])
        action = "announce" if t[0] == ANNOUNCED else "activate"
        expected = self.deployment.registry if action == "announce" else self.deployment.factory
        if row["address"].lower() != expected or len(t) != 3:
            raise ValueError("order event address mismatch")
        offset = integer(data, 0)
        if offset != (32 if action == "announce" else 64):
            raise ValueError("order event format differs")
        spec = decode_spec(data[offset:])
        port, salt = port_address(self.deployment.factory, self.deployment.impl, spec)
        if port != hexed_address(t[1]) or salt != t[2]:
            raise ValueError("order event does not match the port")
        return row["transactionHash"], int(row["logIndex"], 16), int(row["blockNumber"], 16), port, action, json.dumps(spec)

    def scan(self, rpc, head, *, deposits=True):
        low = max(self.deployment.block, min(int(self.meta("cursor", self.deployment.block - 1)), head) + 1 - LOOKBACK)
        if head < low:
            return 0
        invalid = 0
        sources = [self.deployment.registry, self.deployment.factory]
        with self.db:
            past_head = self.db.execute("SELECT DISTINCT port FROM event WHERE block>?", (head,)).fetchall()
            self.db.execute("DELETE FROM event WHERE block>?", (head,))
            for record in past_head:
                self._refresh_event(record["port"])
            self.db.execute("UPDATE ports SET queued=1,sleeping=0 WHERE observed>?", (head,))
        for start in range(low, head + 1, 25_000):
            end = min(start + 24_999, head)
            decoded = []
            seen = set()
            for row in logs(rpc, sources, [[ANNOUNCED, ACTIVATED]], start, end):
                try:
                    seen.add((row["transactionHash"],int(row["logIndex"],16)))
                    decoded.append(self._decode(row))
                except (ValueError, KeyError, TypeError, IndexError):
                    invalid += 1
            with self.db:
                old = self.db.execute("SELECT tx,idx,port FROM event WHERE block BETWEEN ? AND ?", (start, end)).fetchall()
                known = {(r[0], r[1]) for r in old}
                orphan = [(r[0], r[1]) for r in old if (r[0], r[1]) not in seen]
                affected = {r[2] for r in old if (r[0], r[1]) not in seen} | {r[3] for r in decoded}
                self.db.executemany("DELETE FROM event WHERE tx=? AND idx=?", orphan)
                self.db.executemany("INSERT OR REPLACE INTO event VALUES(?,?,?,?,?,?)", decoded)
                for port in affected:
                    self._refresh_event(port)
                # Retry unobserved activations and new events that replaced a block at the same height.
                self.db.executemany("""
                  UPDATE ports SET queued=1,sleeping=0 WHERE port=? AND (observed IS NULL OR observed<? OR ?)
                """, ((port, block, (tx, idx) not in known)
                      for tx, idx, block, port, action, _ in decoded if action == "activate"))
                if orphan:
                    self.db.execute("UPDATE ports SET queued=1,sleeping=0 WHERE observed>=?", (start,))
                self._meta("cursor", end)
        if deposits:
            start = max(self.deployment.block, min(int(self.meta("transfer", head - 1)), head) + 1 - LOOKBACK)
            if start <= head:
                for low in range(start, head + 1, 20_000):
                    high = min(head, low + 19_999)
                    to = {hexed_address(row["topics"][2]) for row in logs(rpc, USDC, [TRANSFER], low, high)}
                    with self.db:
                        self.db.executemany("""
                          UPDATE ports SET queued=1,sleeping=0
                          WHERE port=? AND (terminal_since IS NULL OR terminal_since>=?)
                        """, ((a, head-LOOKBACK) for a in to))
                        self._meta("transfer", high)
        return invalid

    def _refresh_event(self, port):
        latest = self.db.execute("SELECT spec,block FROM event WHERE port=? ORDER BY block DESC LIMIT 1",
                                 (port,)).fetchone()
        if latest is None:
            self.db.execute("DELETE FROM ports WHERE port=?", (port,))
        else:
            deadline_key = f"{json.loads(latest['spec'])['deadline']:020d}"
            self.db.execute("""
              INSERT INTO ports(port,spec,latest,deadline_key) VALUES(?,?,?,?)
              ON CONFLICT(port) DO UPDATE SET spec=excluded.spec,deadline_key=excluded.deadline_key,
                latest=max(ports.latest,excluded.latest)
            """, (port, latest["spec"], latest["block"], deadline_key))

    def refresh(self, rpc, head, timestamp, batch=100, waiting=100):
        if batch < 1:
            raise ValueError("invalid batch size")
        fixed = self.db.execute("""
          SELECT * FROM ports WHERE state=2 OR queued=1 OR (terminal_since IS NOT NULL AND terminal_since>=?)
        """, (head - LOOKBACK,)).fetchall()
        pointer = self.meta("rotation", "")
        requested = self.db.execute("""
          SELECT * FROM ports WHERE (state IS NULL OR state<2) AND sleeping=0 AND queued=0 AND port>?
          ORDER BY port LIMIT ?
        """, (pointer, waiting)).fetchall()
        if len(requested) < waiting:
            requested += self.db.execute("""
              SELECT * FROM ports WHERE (state IS NULL OR state<2) AND sleeping=0 AND queued=0 AND port<=?
              ORDER BY port LIMIT ?
            """, (pointer, waiting - len(requested))).fetchall()
            last = int(self.meta("rotationStamp", timestamp))
            with self.db:
                self._meta("rotationSeconds", max(0, timestamp-last))
                self._meta("rotationStamp", timestamp)
        distinct = {row["port"]: row for row in [*fixed, *requested]}
        work = [{"port": row["port"], "spec": json.loads(row["spec"])} for row in distinct.values()]
        observations = []
        for i in range(0, len(work), batch):
            part = work[i:i+batch]
            try:
                observations.extend(batch_snapshot(rpc, self.deployment, part, hex(head)))
            except ValueError:
                for item in part:
                    try:
                        observations.append(snapshot(rpc, self.deployment, item["spec"], hex(head)))
                    except ValueError:
                        continue
        with self.db:
            for row in observations:
                old = distinct[row["port"]]
                terminal_since = (old["terminal_since"] if old["state"] == row["state"] and old["terminal_since"] is not None
                                  else head) if row["state"] in TERMINAL else None
                sleeping = int(row["state"] == 0 and not row["deployed"]
                               and not row["usdcBalance"] and timestamp >= row["deadline"])
                latest = head if old["state"] != row["state"] else old["latest"]
                self.db.execute("""
                  UPDATE ports SET state=?, observed=?, terminal_since=?, sleeping=?, snapshot=?, queued=0, latest=?
                  WHERE port=?
                """, (row["state"], head, terminal_since, sleeping, json.dumps(row), latest, row["port"]))
            if requested:
                self._meta("rotation", requested[-1]["port"])
        return [(row, json.loads(distinct[row["port"]]["spec"])) for row in observations]

    def waiting_count(self):
        return self.db.execute("""
          SELECT count(*) FROM ports WHERE (state IS NULL OR state<2) AND sleeping=0 AND queued=0
        """).fetchone()[0]

    def display(self, limit=200):
        # The database sorts by state and the fixed-width protocol deadline, never by scan insertion order.
        rows = self.db.execute("""
          SELECT snapshot FROM ports WHERE snapshot IS NOT NULL
          ORDER BY CASE state WHEN 2 THEN 0 WHEN 1 THEN 1 ELSE 2 END,
                   CASE WHEN state IN (1,2) THEN deadline_key ELSE '' END,
                   latest DESC, port LIMIT ?
        """, (limit,)).fetchall()
        return [json.loads(row[0]) for row in rows]


def hexed_address(topic_word):
    return "0x" + unhex(topic_word)[-20:].hex()
