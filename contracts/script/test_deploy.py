"""Exercise deployment planning, transaction recovery and destination checks."""
from argparse import Namespace
import http.client
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from budget import CAP, budget, cancellation_budget, cancellation_price, price
from deploy import Deployment, check_anvil, file_hash
from evm import create
from rpc import RpcError, write_json
from submission import NOT_BROADCAST, Submission

SENDER = "0x" + "0a" * 20
HASH = "0x" + "fe" * 32
RAW = "0x0201"


class FakeRpc:
    def __init__(self):
        self.url = "http://127.0.0.1:29999"
        self.latest = 3
        self.pending = 3
        self.receipt = None
        self.tx = None
        self.requests = []
        self.codes = {}
        self.replies = {
            "eth_gasPrice": "0x1dd08a20", "eth_chainId": "0x1863d",
            "web3_clientVersion": "anvil/1.7.1", "anvil_nodeInfo": {"environment": {}},
        }

    def header(self):
        return {"baseFeePerGas": hex(500_800_000)}

    def number(self, method, *params):
        return int(self.call(method, *params), 16)

    def call(self, method, *params):
        self.requests.append((method, *params))
        if method == "eth_getTransactionCount":
            return hex(self.latest if params[1] == "latest" else self.pending)
        if method == "eth_getTransactionReceipt":
            return self.receipt
        if method == "eth_getTransactionByHash":
            return self.tx
        if method == "eth_getCode":
            return self.codes.get(params[0], "0x")
        if method == "eth_sendRawTransaction":
            if sum(req[0] == method for req in self.requests) == 1:
                raise http.client.RemoteDisconnected()
            self.receipt = {"transactionHash": HASH, "status": "0x1"}
            return HASH
        if method not in self.replies:
            raise RpcError(method, {"code": -32601})
        return self.replies[method]


class DeployTest(unittest.TestCase):
    def row(self):
        return {"label": "PortFactory", "chain": 99901, "nonce": 3, "sender": SENDER, "hash": HASH, "raw": RAW}

    def args(self, folder, **overrides):
        manifest = folder / "manifest.json"
        write_json(manifest, {"nonce": 3})
        return Namespace(**({
            "deployer": SENDER, "command": "execute", "rpc": "http://127.0.0.1:29999",
            "relay": "http://127.0.0.1:29998", "manifest": manifest, "authorize": False,
            "keystore": None, "password_file": None,
        } | overrides))

    def test_create_addresses_and_manifest_hash(self):
        factory = create("0x6ac7ea33f8831ea9dcc53393aaa88b25a785dbf0", 0)
        self.assertEqual(factory, "0xcd234a471b72ba2f1ccf0a70fcaba648a5eecd8d")
        self.assertEqual(create(factory, 1), "0xed3293555d279547c1dd5e0b0dd5cb422bba51de")
        with tempfile.TemporaryDirectory() as work:
            args = self.args(Path(work))
            initial = file_hash(args.manifest)
            self.assertEqual(len(initial), 64)
            write_json(args.manifest, {"nonce": 4})
            self.assertNotEqual(initial, file_hash(args.manifest))

    def test_prices_when_node_offer_below_base_and_replacement_cap(self):
        rpc = FakeRpc()
        rpc.replies["eth_gasPrice"] = hex(500_500_000)
        base, offered, fee = price(rpc)
        self.assertEqual((base, offered, fee), (500_800_000, 500_500_000, 626_000_000))
        self.assertEqual(cancellation_price(fee, fee), 704_250_000)
        self.assertEqual(budget(fee, 21001).gas, 26252)
        with self.assertRaisesRegex(RuntimeError, "exceeds"):
            budget(CAP, 21000)

    def test_cancellation_gas_limit_keeps_the_estimate_margin(self):
        seen = []
        fees = cancellation_budget(640_000_000, 650_000_000, lambda fee: seen.append(fee) or 21001)
        self.assertEqual(seen, [720_000_000])
        self.assertEqual((fees.max_fee, fees.gas, fees.value), (720_000_000, 26252, 0))
        with self.assertRaisesRegex(RuntimeError, "exceeds"):
            cancellation_budget(CAP, CAP, lambda fee: 21000)

    def test_reconcile_queries_receipt_before_visibility_and_nonce(self):
        rpc = FakeRpc()
        row = self.row()
        writes = []
        with patch("submission.ABSENCE_DELAYS", ()):
            self.assertIsNone(Submission(rpc, row, lambda: writes.append(row.copy())).reconcile())
        self.assertEqual(row["submission"], NOT_BROADCAST)
        self.assertEqual([x[0] for x in rpc.requests],
                         ["eth_getTransactionReceipt", "eth_getTransactionByHash", "eth_getTransactionCount",
                          "eth_getTransactionCount"])
        rpc.requests.clear()
        rpc.latest += 1
        with self.assertRaisesRegex(RuntimeError, "nonce consumed"):
            Submission(rpc, row, lambda: None).reconcile()
        rpc.requests.clear()
        rpc.receipt = {"transactionHash": HASH}
        self.assertEqual(Submission(rpc, row, lambda: None).reconcile(), rpc.receipt)
        self.assertEqual(len(rpc.requests), 1)

    def test_same_bytes_are_sent_after_response_loss(self):
        rpc = FakeRpc()
        row = self.row()
        with patch("submission.RETRY_DELAYS", (0.001,)):
            Submission(rpc, row, lambda: None).send(lambda _: rpc.call("eth_sendRawTransaction", row["raw"]))
        entries = [request[1].encode() for request in rpc.requests if request[0] == "eth_sendRawTransaction"]
        self.assertEqual(entries, [b"0x0201", b"0x0201"])

    def test_replacement_gas_and_pending_original_nonce(self):
        rpc = FakeRpc()
        rpc.pending += 1
        row = self.row() | {"replaces": "0x" + "fd" * 32}
        rpc.tx = {"blockNumber": None, "from": SENDER, "nonce": "0x3", "hash": row["replaces"]}
        resolver = Submission(rpc, row, lambda: None)
        self.assertTrue(resolver.reusable_nonce(resolver.nonces()))
        rpc.latest += 1
        self.assertFalse(resolver.reusable_nonce(resolver.nonces()))
        self.assertEqual(cancellation_price(640_000_000, 650_000_000), 720_000_000)

    def test_remote_requires_authorization_and_exact_file_hash_before_connecting(self):
        with tempfile.TemporaryDirectory() as work, patch("deploy.Rpc") as rpc, patch("deploy.sign") as sign:
            args = self.args(Path(work), rpc="https://invalid.invalid")
            with self.assertRaisesRegex(RuntimeError, "authorization"):
                Deployment(args)
            args.authorize = True
            args.keystore = Path(work) / "missing"
            args.password_file = Path(work) / "missing.password"
            with patch.dict("os.environ", {"DEPLOY_MANIFEST_SHA256": "bad"}):
                with self.assertRaisesRegex(RuntimeError, "manifest hash"):
                    Deployment(args)
            rpc.assert_not_called()
            sign.assert_not_called()

    def test_loopback_requires_anvil_before_reading_a_key(self):
        with tempfile.TemporaryDirectory() as work, patch("deploy.sign") as signer:
            args = self.args(Path(work), keystore=Path(work) / "missing")
            rpc = FakeRpc()
            rpc.replies["web3_clientVersion"] = "elsewhere"
            with patch("deploy.Rpc", return_value=rpc):
                with self.assertRaisesRegex(RuntimeError, "Anvil"):
                    Deployment(args)
            signer.assert_not_called()
            self.assertEqual([call[0] for call in rpc.requests], ["eth_chainId", "web3_clientVersion"])
            rpc.replies["web3_clientVersion"] = "anvil"
            del rpc.replies["anvil_nodeInfo"]
            with self.assertRaisesRegex(RuntimeError, "node information"):
                check_anvil(rpc)

    def test_replacement_receipt_requires_empty_address_and_replanning(self):
        rpc = FakeRpc()
        rpc.latest = 4
        stage = {"address": create(SENDER, 3)}
        with tempfile.TemporaryDirectory() as work, patch("deploy.Rpc", return_value=rpc):
            job = Deployment(self.args(Path(work)))
            job._load_journal()
            receipt = {"status": "0x1", "contractAddress": None}
            with self.assertRaisesRegex(RuntimeError, "create and review a new manifest"):
                job._finish_replacement(stage, self.row(), receipt)
            journal = json.loads(job.journal_path.read_text())
            self.assertTrue(journal["needsNewManifest"])


if __name__ == "__main__":
    unittest.main()
