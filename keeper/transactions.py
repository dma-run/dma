"""Single-nonce transaction journal, replacement and receipt accounting."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hmac import compare_digest, digest
import json
import os
from pathlib import Path
import time

from budget import CAP, Budget, cancellation_budget, cancellation_price, estimate_gas, price
from chain import CHAIN, hexed, unhex
from ethcrypto import keccak
from rpc import write_json
from submission import account_nonces, check, submit

NO_SEND = ("capBlocked", "daily_cap")
RETRY_AFTER = 60


def day(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


@dataclass(frozen=True)
class Intent:
    kind: str
    port: str
    tx: dict
    fees: Budget
    request: dict | None = None

    @property
    def identification(self):
        return f"{self.kind}:{self.port}"


class TxJournal:
    def __init__(self, path, signer, role):
        self.path = Path(path)
        self.signer = signer
        self.role = role
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self.crypt = AESGCM(signer.journal_key)
        self.mac_key = digest(signer.journal_key,b"transaction journal authentication","sha256")
        self.aad = (role + ":" + signer.address).encode()
        self.document = {"version": 1, "sender": signer.address, "role": role, "pending": None,
                         "items": {}, "receipts": {}, "daily": {}}
        if self.path.is_file():
            try:
                self.document = json.loads(self.path.read_bytes())
                actual_mac = self.document.pop("integrity")
                if not compare_digest(actual_mac,self.authenticate()):
                    raise ValueError
                if (self.document["version"] != 1 or self.document["sender"] != signer.address
                        or self.document["role"] != role):
                    raise ValueError
                for item in self.document["items"].values():
                    self.open(item["payload"])
                    for attempt in item["attempts"]:
                        raw = self.open(attempt["sealed"])["raw"]
                        if hexed(keccak(unhex(raw))) != attempt["hash"]:
                            raise ValueError
                if self.pending is not None and self.pending not in self.document["items"]:
                    raise ValueError
            except Exception:
                raise ValueError("transaction journal could not be authenticated") from None

    @property
    def pending(self):
        return self.document["pending"]

    @property
    def item(self):
        return self.document["items"].get(self.pending)

    def save(self):
        write_json(self.path, self.document | {"integrity":self.authenticate()}, durable=True)

    def authenticate(self):
        body = json.dumps(self.document,sort_keys=True,separators=(",",":")).encode()
        return digest(self.mac_key,self.aad+body,"sha256").hex()

    def seal(self, value):
        nonce = os.urandom(12)
        return hexed(nonce + self.crypt.encrypt(nonce, json.dumps(value, separators=(",", ":")).encode(), self.aad))

    def open(self, value):
        encrypted = unhex(value)
        return json.loads(self.crypt.decrypt(encrypted[:12], encrypted[12:], self.aad))

    def day(self, stamp):
        return self.document["daily"].get(day(stamp), {"hype": 0, "announcements": 0, "reverted": 0})

    def cap_allows(self, maximum, stamp, cap, *, announcing=False, maximum_count=300):
        if self.role != "relay":
            return True
        spent = self.day(stamp)
        return spent["hype"] + maximum <= cap and spent["announcements"] + int(announcing) <= maximum_count

    def exposure(self, fees):
        # The relay's daily cap covers execution gas. An explicit HYPE withdrawal moves wallet principal.
        return fees.gas * fees.max_fee if self.role == "relay" else fees.upfront

    def begin(self, intent, nonce, stamp, cap, maximum_count):
        if self.pending is not None:
            raise RuntimeError("nonce already tracked")
        maximum = self.exposure(intent.fees)
        if not self.cap_allows(maximum, stamp, cap, announcing=intent.kind == "announce",
                               maximum_count=maximum_count):
            return "daily_cap", None
        index = f"{intent.identification}:{nonce}:{time.time_ns()}"
        self.document["items"][index] = {
            "id": index, "kind": intent.kind, "port": intent.port, "nonce": nonce,
            "payload": self.seal({"tx": intent.tx, "request": intent.request}),
            "attempts": [], "maximum": maximum, "result": None, "reservationDay": day(stamp),
            "firstAt": time.time(), "observedMissing": 0, "block": None, "recovery": False,
        }
        try:
            self.document["pending"] = index
            row = self.append(intent.tx, intent.fees, "request")
        except Exception:
            self.document["items"].pop(index, None)
            self.document["pending"] = None
            raise
        return None, row

    def append(self, tx, fees, kind):
        if fees.max_fee > CAP:
            raise ValueError("transaction exceeds fee cap")
        item = self.item
        raw = self.signer.sign(CHAIN, tx, item["nonce"], fees)
        row = {"hash": hexed(keccak(unhex(raw))), "maxFee": fees.max_fee, "gas": fees.gas,
               "kind": kind, "sealed": self.seal({"raw": raw}), "at": time.time()}
        item["attempts"].append(row)
        item["maximum"] = max(item["maximum"], self.exposure(fees))
        item["observedMissing"] = 0
        self.save()
        return row

    def outcome(self, result):
        self.item["result"] = result
        self.save()

    def mark_missing(self):
        self.item["observedMissing"] += 1
        self.save()
        return self.item["observedMissing"]

    def abandon_attempt(self):
        self.item["maximum"] = 0
        self.document["pending"] = None
        self.save()

    def settle(self, receipt, containing, item=None):
        tracked = self.item
        item = item or tracked
        tx_hash = receipt["transactionHash"].lower()
        match = next(row for row in item["attempts"] if row["hash"] == tx_hash)
        block = int(receipt["blockNumber"], 16)
        stamp = int(containing["timestamp"], 16)
        gas_cost = int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16)
        succeeded = int(receipt["status"], 16) == 1
        if tx_hash not in self.document["receipts"]:
            date = day(stamp)
            spent = self.document["daily"].setdefault(date, {"hype": 0, "announcements": 0, "reverted": 0})
            counted = int(item["kind"] == "announce" and match["kind"] == "request")
            reverted = gas_cost if not succeeded else 0
            spent["hype"] += gas_cost
            spent["announcements"] += counted
            spent["reverted"] += reverted
            self.document["receipts"][tx_hash] = {
                "date": date, "gasCost": gas_cost, "announcements": counted, "reverted": reverted,
                "block": block, "blockHash": receipt["blockHash"], "timestamp": stamp, "item": item["id"],
            }
        item.update(maximum=0, block=block, receipt=tx_hash,
                    result=item["result"] or ("included" if succeeded else "reverted"))
        if tracked and tracked["id"] != item["id"]:
            tracked.update(maximum=0, result=tracked["result"] or "superseded")
        self.document["pending"] = None
        self.save()
        return item

    def undo_receipt(self, tx_hash, *, recover_request=True):
        record = self.document["receipts"].pop(tx_hash)
        daily = self.document["daily"][record["date"]]
        daily["hype"] -= record["gasCost"]
        daily["announcements"] -= record["announcements"]
        daily["reverted"] -= record["reverted"]
        item = self.document["items"][record["item"]]
        item["block"] = None
        item["receipt"] = None
        item["recovery"] = recover_request
        if item["result"] in ("included", "reverted"):
            item["result"] = None
        self.save()
        return item

    def find(self, kind, port):
        return next((row for row in reversed(tuple(self.document["items"].values()))
                     if row["kind"] == kind and row["port"] == port and (
                         row["id"] == self.pending or row["result"] == "included" or row["recovery"]
                     )), None)


class Transmitter:
    def __init__(self, read, send, journal, *, cap=20_000_000_000_000_000, maximum_count=300,
                 activation_cap=15_000_000_000_000_000, clock=time.time, verify_send=None):
        self.read = read
        self.send = send
        self.journal = journal
        self.cap = cap
        self.maximum_count = maximum_count
        self.activation_cap = activation_cap
        self.clock = clock
        self.sender = journal.signer.address
        self.blocked = None
        self.verify_send = verify_send

    def _send(self, attempt):
        if self.verify_send:
            self.verify_send()
        raw = self.journal.open(attempt["sealed"])["raw"]
        out = submit(self.send, raw, attempt["hash"], self.journal.save)
        attempt["submission"] = out
        attempt["lastSendAt"] = self.clock()
        self.journal.save()
        return attempt["hash"] if out == "accepted" else None

    def start(self, intent, stamp):
        if self.journal.pending is not None:
            return "busy", None
        if intent.fees.max_fee > CAP:
            return "capBlocked", None
        if intent.kind == "activate" and self.journal.day(stamp)["reverted"] + intent.fees.upfront > self.activation_cap:
            self.blocked = "activation_daily_cap"
            return "daily_cap", None
        latest, pending = account_nonces(self.read, self.sender)
        if latest != pending:
            return "busy", None
        error, attempt = self.journal.begin(intent, latest, stamp, self.cap, self.maximum_count)
        if error:
            self.blocked = error
            return error, None
        self.blocked = None
        tx_hash = self._send(attempt)
        return ("accepted" if tx_hash else "relay_offline"), tx_hash

    def advance(self, stamp, *, choose, revalidate, relay_candidate=None, receipt_result=None, head=None):
        item = self.journal.item
        if item is None:
            return None
        attempts = item["attempts"]
        row = attempts[-1]
        owners = {a["hash"]:item for a in attempts}
        if self.journal.role == "keeper":
            for other in self.journal.document["items"].values():
                if other["nonce"] == item["nonce"] and other["block"] is None:
                    for attempt in other["attempts"]:
                        owners.setdefault(attempt["hash"], other)
        status, receipt = check(self.read, self.sender, item["nonce"], list(owners))
        if status == "mined":
            header = head if head and head.get("number") == receipt["blockNumber"] else self.read.header(receipt["blockNumber"])
            if receipt["blockHash"] != header["hash"]:
                return "unknown"
            winner = owners[receipt["transactionHash"].lower()]
            if self.journal.role == "relay" and item["result"] is None and int(receipt["status"],16) == 0:
                outcome = revalidate(item,self.journal.open(item["payload"]))
                if outcome:
                    self.journal.outcome(outcome)
            if receipt_result and item["result"] is None and int(receipt["status"],16) == 1:
                outcome = receipt_result(item,receipt)
                if outcome:
                    self.journal.outcome(outcome)
            self.journal.settle(receipt, header, winner)
            self.blocked = None
            return "mined"
        payload = self.journal.open(item["payload"])
        original = payload["tx"]
        if self.journal.role == "relay" and item["result"] is None:
            outcome = revalidate(item, payload)
            if outcome:
                self.journal.outcome(outcome)
        if status == "unknown":
            return status
        if status == "not_broadcast":
            missing = self.journal.mark_missing()
            if missing < 2:
                return status
            if row["kind"] == "cleanup":
                return self._send(row)
            if item["result"] or self.journal.role == "relay" and self.clock() - row["at"] >= RETRY_AFTER:
                # The signed request could still be held by a different node.
                status = "pending"
            elif row.get("submission") == "rejected" or self.clock() - row["at"] >= RETRY_AFTER:
                self.journal.abandon_attempt()
                return "not_broadcast"
            else:
                if self.clock() - row.get("lastSendAt", 0) >= 1:
                    return self._send(row)
                return status
        if status != "pending":
            return status
        if self.clock() - row["at"] < RETRY_AFTER and not (
            self.journal.role == "relay" and item["result"] and row["kind"] != "cleanup"
        ):
            return status
        _, _, market = price(self.read, head)
        try:
            bumped = cancellation_price(row["maxFee"], market)
        except RuntimeError:
            self.blocked = "capBlocked"
            return self.blocked

        if self.journal.role == "relay":
            action = None
            if item["result"] is None:
                if relay_candidate is None:
                    raise ValueError("relay replacement requires fresh validation")
                result = relay_candidate(item, payload, bumped, row["gas"])
                if isinstance(result, Intent):
                    if result.tx != original:
                        raise RuntimeError("relay replacement changed the request")
                    action = result
                else:
                    self.journal.outcome(result)
        else:
            action = choose(bumped)
        if action is None:
            tx = {"from": self.sender, "to": self.sender, "data": "0x", "value": "0x0"}
            fees = cancellation_budget(row["maxFee"], market, lambda p: estimate_gas(self.read, tx, p))
            kind = "cleanup"
        else:
            tx, fees, kind = action.tx, action.fees, "request"
            if action.kind == "activate" and self.journal.day(stamp)["reverted"] + fees.upfront > self.activation_cap:
                self.blocked = "activation_daily_cap"
                return self.blocked
        maximum = max(item["maximum"], self.journal.exposure(fees))
        if not self.journal.cap_allows(maximum, stamp, self.cap, announcing=item["kind"] == "announce",
                                       maximum_count=self.maximum_count):
            self.blocked = "daily_cap"
            return self.blocked
        prev = self.journal.append(tx, fees, kind)
        self.blocked = None
        return self._send(prev)
