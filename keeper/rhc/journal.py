"""Sender-scoped nonce journal. Reservations, attempts and receipts commit together."""
from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from eth_account import Account
from eth_utils import keccak

from .actions import CAP, Job, prepare
from .index import ACTIVATED, ANNOUNCED, CLONE_EVENTS, check_fill, decode_clone, decode_origin
from .order import normalize
from .rpc import CHAIN, SEND, Failure, hx, quantity, require, unhex
from .status import snapshot
from .storage import atomic, encode_json, private, read_json

REORG_DEPTH = 300
REPRICE_SECONDS = 60
NON_ACTIONABLE = {"expired", "not_cancellable", "ended", "already_announced", "Ended",
                  "Underfunded", "NotDue", "LatchMissing", "BelowFloor", "no_reward", "unprofitable"}


def signer_from_fd(path, fd):
    """Decrypt a local v3 keystore. The passphrase arrives only on an inherited descriptor."""
    private(path)
    try:
        wallet = read_json(path)
        with os.fdopen(fd, "rb") as stream:
            password = stream.read(4097).rstrip(b"\r\n")
        require(0 < len(password) <= 4096 and wallet["version"] == 3, "invalid_signer")
        account = Account.from_key(Account.decrypt(wallet, password))
        if "address" in wallet:
            require(account.address[2:].lower() == wallet["address"].lower().removeprefix("0x"), "wrong_signer")
        return account
    except Exception:
        raise Failure("invalid_signer") from None


@contextmanager
def exclusive(sender):
    """Disallow another local process using the same account, even under a different state path."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.bind("\0dma-rhc-v2-" + sender.lower())
        except OSError:
            raise Failure("sender_in_use") from None
        yield


def nonces(rpc, sender):
    return tuple(rpc.number("eth_getTransactionCount", sender, tag) for tag in ("latest", "pending"))


def sealed_job(key, job, aad):
    iv = os.urandom(12)
    return hx(iv + AESGCM(key).encrypt(iv, encode_json(asdict(job)), aad))


def receipt_cost(receipt, attempt):
    used = quantity(receipt["gasUsed"])
    rate = quantity(receipt["effectiveGasPrice"])
    require(0 < used <= attempt["gas"] and 0 <= rate <= attempt["fee"] <= CAP, "invalid_receipt")
    return used * rate


class Journal:
    def __init__(self, path, deployment, role, signer, *, limit, announcements=0):
        self.sender = signer.address.lower()
        require(role in ("relay", "keeper") and (role == "keeper") == (self.sender == deployment.owner) and
                self.sender != deployment.data["deployer"], "wrong_signer")
        require(type(limit) is int and limit > 0 and type(announcements) is int and
                announcements >= int(role == "relay"), "explicit_budget_required")
        self.role, self.limit, self.announcements = role, limit, announcements
        self.key = hmac.digest(bytes(signer.key), b"dma-local-journal-v2", "sha256")
        self.identity = [deployment.id, self.sender, role]
        self.path = Path(path) / "sealed"
        self.path.mkdir(mode=0o700, exist_ok=True)
        private(self.path, True)
        self.path /= "sender.json"
        if self.path.exists():
            private(self.path)
            doc = read_json(self.path)
            require(doc["identity"] == self.identity, "foreign_journal")
            tag = doc.pop("mac")
            require(hmac.compare_digest(self._mac(doc), tag), "invalid_journal")
            self.entries, self.start = doc["entries"], doc["start"]
        else:
            self.entries, self.start = [], None
        self.blocked = None

    def _mac(self, doc):
        return hmac.new(self.key, encode_json(doc), hashlib.sha256).hexdigest()

    def save(self):
        doc = dict(identity=self.identity, entries=self.entries, start=self.start)
        atomic(self.path, {**doc, "mac": self._mac(doc)})

    def bind(self, rpc):
        if self.start is None:
            current, pending = nonces(rpc, self.sender)
            require(current == pending, "nonce_conflict")
            self.start = current
            self.save()

    def _aad(self, entry):
        return encode_json([*self.identity, entry["nonce"], entry["kind"], entry["port"]])

    def open(self, entry):
        sealed = unhex(entry["sealed"])
        obj = json.loads(AESGCM(self.key).decrypt(sealed[:12], sealed[12:], self._aad(entry)))
        obj["spec"] = normalize(obj["spec"], internal=True)
        return Job(**obj)

    @property
    def pending(self):
        return next((e for e in self.entries if e["receipt"] is None), None)

    def usage(self, stamp, skip=None):
        spent = count = reserved = reserved_count = 0
        for e in self.entries:
            r = e["receipt"]
            if r:
                if r["timestamp"] // 86400 == stamp // 86400:
                    if self.role == "relay" or not r["success"]:
                        spent += r["cost"]
                    count += int(e["kind"] == "announce" and not r["cleanup"])
            elif e is not skip:
                reserved += max(a["maximum"] for a in e["attempts"])
                reserved_count += int(e["kind"] == "announce")
        return dict(spentWei=spent, reservedWei=reserved, announcements=count,
                    reservedAnnouncements=reserved_count,
                    remainingWei=max(0, self.limit - spent - reserved),
                    announcementsRemaining=max(0, self.announcements - count - reserved_count))

    def allow(self, stamp, kind, maximum, previous=None, cleanup=False):
        usage = self.usage(stamp, previous)
        if previous:
            maximum = max(maximum, *(a["maximum"] for a in previous["attempts"]))
        if self.role == "relay":
            require(maximum <= usage["remainingWei"] and
                    (kind != "announce" or usage["announcementsRemaining"] > 0), "daily_cap")
        elif kind == "activate" and not cleanup:
            require(maximum <= usage["remainingWei"], "daily_cap")

    def record(self, job, nonce, attempt, previous):
        if previous is None:
            require(self.pending is None and nonce == self.start + len(self.entries), "nonce_conflict")
            previous = dict(nonce=nonce, port=job.port, kind=job.kind, attempts=[attempt], receipt=None)
            previous["sealed"] = sealed_job(self.key, job, self._aad(previous))
            self.entries.append(previous)
        else:
            previous["attempts"].append(attempt)
        self.save()
        return previous

    def reconcile(self, rpc, head):
        """A reorg invalidates the entire suffix, including receipt times and daily usage."""
        changed = False
        # A canonical descendant commits to the whole prefix. Normally only the tip needs a read.
        for entry in reversed(self.entries):
            receipt = entry["receipt"]
            if not receipt:
                continue
            height = receipt["block"]
            if height <= head["block"] and rpc.header(height)["hash"] == receipt["hash"]:
                break
            require(not entry.get("final"), "deep_reorg")
            entry["receipt"] = None
            changed = True
        for entry in reversed(self.entries):
            if entry.get("final"):
                break
            if entry["receipt"] and entry["receipt"]["block"] + REORG_DEPTH < head["block"]:
                entry.update(final=True, sealed=None)
                changed = True
        if changed:
            self.save()

    def settle(self, entry, rec, attempt, header, *, filled_slice=None):
        require(entry is self.pending and entry["receipt"] is None, "already_settled")
        ok = quantity(rec["status"])
        require(ok in (0, 1), "invalid_receipt")
        entry["receipt"] = dict(block=header["block"], hash=header["hash"], timestamp=header["timestamp"],
                                txHash=attempt["hash"], success=bool(ok), cleanup=attempt["cleanup"],
                                gasUsed=quantity(rec["gasUsed"]), effectiveGasPrice=quantity(rec["effectiveGasPrice"]),
                                cost=receipt_cost(rec, attempt))
        if filled_slice is not None:
            entry["receipt"]["slice"] = filled_slice
        self.save()
        return entry["receipt"]


def sign(signer, quote, nonce):
    require(0 < quote.tip <= quote.fee <= CAP and quote.estimate <= quote.gas, "gas_cap")
    signed = signer.sign_transaction(quote.tx(nonce))
    raw = bytes(signed.raw_transaction)
    require(Account.recover_transaction(raw) == signer.address and keccak(raw) == bytes(signed.hash),
            "signature_mismatch")
    return hx(raw), hx(signed.hash)


class Sender:
    def __init__(self, rpc, deployment, journal, signer, *, clock=time.time, report=None):
        self.rpc, self.d, self.j, self.signer = rpc, deployment, journal, signer
        self.address = journal.sender
        self.clock = clock
        self.report = report or (lambda **_: None)
        require(signer.address.lower() == self.address, "wrong_signer")
        self.d.verify(rpc, send=True)
        require(not unhex(rpc.call("eth_getCode", self.address, "latest")), "sender_has_code")
        journal.bind(rpc)

    def submit(self, job, *, previous=None, replay=False, cleanup=False, until=None):
        require((self.j.role == "relay" and job.kind in ("announce", "cancel")) or
                (self.j.role == "keeper" and job.kind in ("activate", "burst", "refund")), "wrong_action")
        require(previous is self.j.pending, "pending")
        prior = previous["attempts"][-1] if previous else None
        nonce = previous["nonce"] if previous else self.j.start + len(self.j.entries)
        self.d.verify(self.rpc, send=True)
        q = prepare(self.rpc, self.d, self.address, job, prior=prior, replay=replay, cleanup=cleanup,
                    simulated=lambda: self.report(event="simulation", kind=job.kind, port=job.port))
        if prior and not cleanup:
            require(not prior["cleanup"] and prior["to"] == q.to and
                    prior["dataHash"] == q.summary()["dataHash"], "changed_request")
        require(self.rpc.number("eth_getBalance", self.address, "latest") >= q.gas * q.fee, "insufficient_eth")
        current, pending = nonces(self.rpc, self.address)
        require(current == nonce and (pending == nonce or previous and pending == nonce + 1 and not replay),
                "nonce_conflict")
        self.j.allow(q.head["timestamp"], job.kind, q.gas * q.fee, previous, cleanup)
        require(until is None or time.monotonic() < until, "busy")
        raw, digest = sign(self.signer, q, nonce)
        if replay:
            require(prior["hash"] == digest, "different_replay")
            prior["at"] = self.clock()
            self.j.save()
        else:
            prior = dict(**q.summary(), hash=digest, at=self.clock(), cleanup=cleanup, accepted=False)
            self.j.record(job, nonce, prior, previous)
        self.report(event="submit", port=job.port, nonce=nonce, kind="cleanup" if cleanup else job.kind,
                    txHash=digest, replay=replay, **q.summary())
        try:
            accepted = self.rpc.call(SEND, raw, lane="submit")
            require(accepted == digest, "submission_unknown")
        except Failure:
            return "submission_unknown", digest
        prior["accepted"] = True
        self.j.save()
        return "submitted", digest

    def observe(self, entry):
        mined, waiting = [], []
        for attempt in entry["attempts"]:
            digest = attempt["hash"]
            rec = self.rpc.call("eth_getTransactionReceipt", digest, lane="receipt")
            tx = self.rpc.call("eth_getTransactionByHash", digest, lane="receipt")
            if tx:
                require(tx["hash"] == digest and tx["from"].lower() == self.address and
                        tx["to"].lower() == attempt["to"] and quantity(tx["nonce"]) == entry["nonce"]
                        and quantity(tx["chainId"]) == CHAIN and quantity(tx["value"]) == 0 and
                        hx(keccak(unhex(tx["input"]))) == attempt["dataHash"] and
                        quantity(tx["maxFeePerGas"]) == attempt["fee"] and
                        quantity(tx["maxPriorityFeePerGas"]) == attempt["tip"] and
                        quantity(tx["gas"]) == attempt["gas"],
                        "tx_mismatch")
            if rec:
                require(tx and rec["transactionHash"] == digest and rec["blockHash"] == tx["blockHash"]
                        and rec["blockNumber"] == tx["blockNumber"] and rec["from"].lower() == self.address
                        and quantity(rec["transactionIndex"]) == quantity(tx["transactionIndex"])
                        and rec["to"].lower() == attempt["to"], "receipt_mismatch")
                h = self.rpc.header(quantity(rec["blockNumber"]))
                require(h["hash"] == rec["blockHash"], "reorg")
                mined.append((entry, rec, attempt, h))
            elif tx:
                require(tx.get("blockNumber") is None and tx.get("blockHash") is None, "receipt_unknown")
                waiting.append(digest)
        require(len(mined) + len(waiting) <= 1, "nonce_conflict")
        if mined:
            _, rec, attempt, h = mined[0]
            filled_slice = self.check_result(entry, rec, attempt)
            self.rpc.canonical(h)
            receipt = self.j.settle(*mined[0], filled_slice=filled_slice)
            self.report(event="receipt", kind=entry["kind"], port=entry["port"], **receipt)
            return "mined"
        current, pending = nonces(self.rpc, self.address)
        require(current == entry["nonce"] and
                (pending == current or waiting and pending == current + 1), "nonce_conflict")
        return "pending" if waiting else "missing"

    def check_result(self, entry, receipt, attempt):
        if attempt["cleanup"] or quantity(receipt["status"]) == 0:
            return
        job = self.j.open(entry)
        return check_result(self.rpc, self.d, self.address, job, receipt, attempt)

    def advance(self):
        self.j.blocked = None
        self.j.reconcile(self.rpc, self.rpc.header())
        entry = self.j.pending
        if not entry:
            return "idle"
        outcome = self.observe(entry)
        if outcome == "mined":
            return outcome
        job, prior = self.j.open(entry), entry["attempts"][-1]
        age = self.clock() - prior["at"]
        if age < 1:
            return outcome
        cleanup = prior["cleanup"]
        if outcome == "pending" and age < REPRICE_SECONDS:
            if cleanup:
                return outcome
            from .actions import check_job
            try:
                check_job(self.rpc, self.d, job, self.rpc.header())
                return outcome
            except Failure as err:
                if err.reason not in NON_ACTIONABLE:
                    raise
                cleanup = True
        replay = outcome == "missing" and cleanup == prior["cleanup"]
        while True:
            try:
                return self.submit(job, previous=entry, replay=replay, cleanup=cleanup)[0]
            except Failure as exc:
                if exc.reason == "needs_replacement" and replay:
                    replay = False
                    continue
                if not cleanup and (exc.reason in NON_ACTIONABLE | {"changed_request"} or
                                    exc.reason == "daily_cap" and self.j.role == "keeper"):
                    cleanup, replay = True, False
                    continue
                self.j.blocked = exc.reason
                raise


def check_result(rpc, deployment, sender, job, receipt, attempt):
    expected = dict(activate="Burst", burst="Burst", cancel="Cancelled", refund="Refunded", announce="PortAnnounced")
    activation = found = None
    for log in receipt["logs"]:
        if not log["topics"]:
            continue
        signature, emitter = log["topics"][0], log["address"].lower()
        if (signature, emitter) in ((ANNOUNCED, deployment.registry), (ACTIVATED, deployment.factory)):
            addr, name, data = decode_origin(deployment, log)
            if addr != job.port:
                continue
        elif emitter == job.port and signature in CLONE_EVENTS:
            name, data = decode_clone(job.spec, log)
        else:
            continue
        require(not log.get("removed") and all(log[k] == receipt[k] for k in
                ("transactionHash", "transactionIndex", "blockHash", "blockNumber")), "receipt_mismatch")
        if name == "PortActivated" and job.kind == "activate":
            require(activation is None, "duplicate_result")
            activation = quantity(log["logIndex"]), int(data["activePrincipal"])
        if name == expected[job.kind]:
            require(found is None, "duplicate_result")
            found = log, data
    require(found is not None, "missing_result")
    log, data = found
    if job.kind in ("cancel", "refund"):
        require(data["caller"] == sender, "wrong_caller")
    if job.kind not in ("activate", "burst"):
        return

    n = data["slice"]
    if job.kind == "activate":
        require(activation and activation[0] < quantity(log["logIndex"]), "missing_activation")
        require(job.done == 0 and n == 1 and data["keeper"] == deployment.executor, "wrong_burst")
    else:
        # burst() takes no slice argument. Other keepers may fill between signing and inclusion.
        require(n > job.done and data["keeper"] == sender, "wrong_burst")
    require(int(data["keeperFee"]) == attempt["reward"], "wrong_burst")
    height = quantity(receipt["blockNumber"])
    events = [row for row in rpc.logs(job.port, [log["topics"][0]], height, height)
              if row["transactionHash"] == attempt["hash"]]
    require(len(events) == 1 and all(events[0][k] == log[k] for k in
            ("blockHash", "transactionIndex", "logIndex", "topics", "data")), "unconfirmed_burst")
    # Current done is a lower bound check, never the source of the mined slice.
    # The immutable principal remains readable even when the receipt block's state has expired.
    head = rpc.header()
    state = snapshot(rpc, deployment, job.spec, head)
    require(head["block"] >= height and state["done"] >= n and
            (not activation or activation[1] == state["activePrincipal"]), "unconfirmed_burst")
    check_fill(job.spec, state["activePrincipal"], data)
    rpc.canonical(head)
    return n
