"""Resolve a journaled transaction through RPC before materializing its effects."""
from hashlib import sha256
import re
import time
from urllib.error import HTTPError

from rpc import RpcError
from evm import require

RETRY_DELAYS = (0.5, 1.0)
ABSENCE_DELAYS = (0.5, 1.0)
RECEIPT_SECONDS = 60
PENDING_SECONDS = 180
POLL_SECONDS = 0.5
NOT_BROADCAST = "not_broadcast"


def data_fingerprint(data):
    return sha256(bytes.fromhex(data[2:])).hexdigest()


def error_detail(exc):
    if isinstance(exc, RpcError) and isinstance(exc.error, dict):
        code = exc.error.get("code")
        message = str(exc.error.get("message", str(exc)))
    elif isinstance(exc, HTTPError):
        code, message = exc.code, f"HTTP {exc.code}"
    elif isinstance(exc, OSError):
        code, message = 0, type(exc).__name__
    else:
        code, message = "invalid response", type(exc).__name__
    # Provider error text can echo the original request or an upstream address.
    message = re.sub(r"https?://\S+", "[endpoint]", message)
    message = re.sub(r"(?i)(?:0x)?[0-9a-f]{64,}", "[hex redacted]", message)
    message = " ".join(message.split())[:300]
    return {"code": code, "message": message}


def retryable(error):
    code = error["code"]
    message = error["message"].lower()
    return (
        code in (0, 408, 429, -32005, -32017, -32603, "invalid response", "mismatched id")
        or isinstance(code, int) and 500 <= code < 600
        or code == -32000 and message == "upstream unavailable"
        or any(phrase in message for phrase in ("already known", "already imported", "already in mempool"))
        or re.search(r"\bknown transaction\b", message) is not None
    )


class Submission:
    def __init__(self, rpc, row, save):
        self.rpc = rpc
        self.row = row
        self.save = save

    def state(self, name):
        if self.row.get("submission") != name:
            self.row["submission"] = name
            self.save()

    def attach_hash(self, tx_hash):
        require(isinstance(tx_hash, str) and re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash),
                "invalid broadcast hash")
        require(not self.row.get("hash") or self.row["hash"].lower() == tx_hash.lower(),
                "broadcast hash mismatch")
        if not self.row.get("hash"):
            self.row["hash"] = tx_hash.lower()
            self.save()

    def nonces(self):
        return tuple(self.rpc.number("eth_getTransactionCount", self.row["sender"], block)
                     for block in ("latest", "pending"))

    def unused_nonce(self, nonces):
        return nonces == (self.row["nonce"],) * 2

    def reusable_nonce(self, nonces):
        if self.unused_nonce(nonces):
            return True
        replaced = self.row.get("replaces")
        if replaced is None or nonces[0] != self.row["nonce"]:
            return False
        pending = self.rpc.call("eth_getTransactionByHash", replaced)
        return (
            pending is not None
            and pending["blockNumber"] is None
            and int(pending["nonce"], 16) == self.row["nonce"]
            and pending["from"].lower() == self.row["sender"]
        )

    def match_fork_transaction(self, tx):
        row = self.row
        return (
            tx["from"].lower() == row["sender"].lower()
            and int(tx["nonce"],16) == row["nonce"]
            and (tx["to"] or "").lower() == (row["target"] or "").lower()
            and int(tx["value"],16) == row["value"]
            and int(tx["gas"],16) == row["gasLimit"]
            and tx["type"] == "0x2"
            and int(tx["maxFeePerGas"],16) == row["maxFeePerGas"]
            and int(tx["maxPriorityFeePerGas"],16) == 0
            and data_fingerprint(tx["input"]) == row["forkDataHash"]
        )

    def find_fork_hash(self):
        # Anvil supplies the impersonated hash. If its reply was lost, bind the
        # hash from the fork to the recorded sender, nonce and envelope.
        if self.unused_nonce(self.nonces()):
            return
        tip = self.rpc.number("eth_blockNumber")
        blocks = ("pending", *(hex(n) for n in range(tip, self.row["forkStartBlock"]-1, -1)))
        for block in blocks:
            header = self.rpc.call("eth_getBlockByNumber", block, True)
            if header:
                for tx in header["transactions"]:
                    if self.match_fork_transaction(tx):
                        self.attach_hash(tx["hash"])
                        return

    def probe(self):
        if not self.row.get("hash") and "forkStartBlock" in self.row:
            self.find_fork_hash()
        tx_hash = self.row.get("hash")
        if tx_hash is None:
            return None, False
        receipt = self.rpc.call("eth_getTransactionReceipt", tx_hash)
        if receipt is not None:
            require(receipt["transactionHash"].lower() == tx_hash.lower(), "receipt hash mismatch")
            return receipt, True
        tx = self.rpc.call("eth_getTransactionByHash", tx_hash)
        if tx is not None:
            require(tx["hash"].lower() == tx_hash.lower(), "transaction lookup hash mismatch")
        return None, tx is not None

    def unresolved(self, reason, started):
        self.row["resolutionError"] = reason
        self.row["waitSeconds"] = round(time.monotonic() - started, 3)
        self.row["submission"] = "unresolved"
        self.save()
        row = self.row
        raise RuntimeError(f"{row['label']} chain={row['chain']} hash={row.get('hash')} nonce={row['nonce']} "
                           f"after {row['waitSeconds']}s: {reason}")

    def wait_receipt(self, started, seen=False):
        if seen:
            self.state("pending")
        while True:
            receipt, visible = self.probe()
            if receipt is not None:
                return receipt
            if visible:
                seen = True
                self.state("pending")
            elapsed = time.monotonic() - started
            limit = PENDING_SECONDS if seen else RECEIPT_SECONDS
            if elapsed >= limit:
                self.unresolved("receipt timed out", started)
            time.sleep(min(POLL_SECONDS, limit - elapsed))

    def reconcile(self, started=None):
        started = time.monotonic() if started is None else started
        used = None
        for delay in (0, *ABSENCE_DELAYS):
            if delay:
                time.sleep(delay)
            receipt, visible = self.probe()
            if receipt is not None:
                return receipt
            if visible:
                return self.wait_receipt(started, seen=True)
            nonces = self.nonces()
            if nonces[0] > self.row["nonce"]:
                self.unresolved(f"nonce consumed without matching receipt (latest={nonces[0]})", started)
            if not self.reusable_nonce(nonces):
                used = nonces
        if used is not None:
            self.unresolved(f"nonce cannot be reused (latest={used[0]}, pending={used[1]})", started)
        self.state(NOT_BROADCAST)
        return None

    def send(self, transmit):
        started = time.monotonic()
        for attempt, delay in enumerate((0, *RETRY_DELAYS), 1):
            if delay:
                time.sleep(delay)
                receipt, visible = self.probe()
                if receipt is not None:
                    return receipt
                if visible:
                    return self.wait_receipt(started, seen=True)
                nonces = self.nonces()
                if not self.reusable_nonce(nonces):
                    self.unresolved(f"nonce changed during send (latest={nonces[0]}, pending={nonces[1]})", started)
            self.row["broadcastAttempts"] = attempt
            self.save()
            try:
                tx_hash = transmit(attempt)
                if not isinstance(tx_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
                    raise RpcError("broadcast", {"code": "invalid response", "message": "Missing valid transaction hash"})
            except (RpcError, OSError, ValueError) as exc:
                error = error_detail(exc)
                self.row.setdefault("broadcastErrors", []).append({"attempt": attempt, **error})
                self.save()
                if not retryable(error):
                    receipt = self.reconcile(started)
                    if receipt is not None:
                        return receipt
                    raise RuntimeError(f"{self.row['label']}: broadcast rejected ({error['code']}) "
                                       f"{error['message']}") from None
                receipt, visible = self.probe()
                if receipt is not None:
                    return receipt
                if visible:
                    return self.wait_receipt(started, seen=True)
            else:
                self.attach_hash(tx_hash)
                self.state("pending")
                return self.wait_receipt(started)
        self.unresolved("send attempts exhausted without a transaction or receipt", started)


def submit(rpc, raw, expected, save):
    """Persist the prepared envelope and make one bounded submission attempt."""
    save()
    try:
        sent = rpc.send(raw)
        if not isinstance(sent, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", sent):
            return "unknown"
        require(sent.lower() == expected.lower(), "broadcast hash mismatch")
        return "accepted"
    except (RpcError, OSError, ValueError) as exc:
        error = error_detail(exc)
        return "unknown" if retryable(error) else "rejected"


def account_nonces(rpc, sender):
    return tuple(int(value, 16) for value in rpc.batch([
        ("eth_getTransactionCount", [sender, tag]) for tag in ("latest", "pending")
    ]))


def check(rpc, sender, nonce, hashes):
    """Check all candidate receipts, then visibility, then the account nonces."""
    for tx_hash in hashes:
        receipt = rpc.call("eth_getTransactionReceipt", tx_hash)
        if receipt is not None:
            require(receipt["transactionHash"].lower() == tx_hash.lower(), "receipt hash mismatch")
            return "mined", receipt
    visible = False
    for tx_hash in hashes:
        tx = rpc.call("eth_getTransactionByHash", tx_hash)
        if tx is not None:
            require(tx["hash"].lower() == tx_hash.lower(), "transaction lookup hash mismatch")
            visible = True
    latest, pending = account_nonces(rpc, sender)
    if latest != nonce or pending not in (nonce, nonce + 1):
        return "unknown", None
    if visible:
        return "pending", None
    return ("not_broadcast" if pending == nonce else "unknown"), None
