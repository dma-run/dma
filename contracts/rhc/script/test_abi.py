"""Check the public contract interfaces against the protocol ABI."""
import unittest
import json
import re
import subprocess
from pathlib import Path

from eth_abi import decode, encode
from eth_utils import keccak

ROOT = Path(__file__).resolve().parents[1]


def artifact(name):
    return json.loads((ROOT / "out" / f"{name}.sol" / f"{name}.json").read_text())


def forge_logs(test):
    result = subprocess.run(["forge", "test", "--offline", "--color", "never", "--match-test", "^" + test + r"\(\)$", "-vv"],
                            cwd=ROOT, capture_output=True, text=True, check=True)
    if result.stdout.count("[PASS]") != 1 or "[SKIP]" in result.stdout:
        raise RuntimeError(f"{test} did not run")
    return re.findall(r"^  (\w+): 0x([a-fA-F0-9]+)$", result.stdout, re.M)



LEG = "(address,uint16,uint256,uint24,int24,address,uint24,int24,address)"
SPEC = f"(uint8,uint64,address,address,address,uint128,uint128,uint128,uint128,uint128,uint8,uint16,uint32,uint64,bytes32,uint64,{LEG}[])"
SNAPSHOT = "(address,bytes32,bool,bool,uint8,uint8,uint8,uint256,uint128,uint128,uint128,uint64,uint64,uint64,uint64,bool,bool,bool,bool,uint256[])"
SUMMARY = "(address,bool,bool,uint8,uint8,uint8,uint256,uint128,uint64,uint64,uint64,address,address)"
FACTORY_STATE = ("address", "address", "uint256", "address", "address", "address")
PROFILE = ("uint256", "bool", "address", "uint256", "uint256", "uint256")


def view(results):
    return "view", results


def write(*results):
    return "nonpayable", results


def getters(names, result):
    return {f"{name}()": view((result,)) for name in names.split()}


FUNCTIONS = {
    "PortRegistry": {
        **getters("portFactory", "address"),
        f"announce({SPEC})": write("address", "bytes32"),
    },
    "PortFactory": {
        **getters("usdg poolManager portImpl token tokenSetter", "address"),
        **getters("latchThreshold", "uint256"),
        "setToken(address)": write(),
        f"predictPort({SPEC})": view(("address", "bytes32")),
        f"activate({SPEC})": write("address"),
        f"cancel({SPEC},bytes32)": write("address"),
        f"refund({SPEC})": write("address"),
        f"sweep({SPEC},address)": write("address"),
    },
    "Port": {
        **getters("factory usdg poolManager", "address"),
        **getters("status done", "uint8"),
        **getters("activatedAt lastBurstAt nextDueAt", "uint64"),
        **getters("salt", "bytes32"),
        **getters("activePrincipal", "uint128"),
        "getSpec()": view((SPEC,)),
        "burst()": write("uint256[]"),
        "cancel(bytes32)": write(),
        "refund()": write(),
        "sweep(address)": write(),
        f"initializeActive(bytes32,{SPEC},uint128,uint256)": write(),
        f"initializeIdle(bytes32,{SPEC},bool)": write(),
        "cancelFromFactory(bytes32,address)": write(),
        "refundFromFactory(address)": write(),
        "sweepFromFactory(address,address)": write(),
        "unlockCallback(bytes)": write("bytes"),
    },
    "KeeperExecutor": {
        **getters("owner factory", "address"),
        f"activateAndBurst({SPEC})": write("address", "uint256[]"),
        "withdraw(address,uint256)": write(),
    },
    "PortLens": {
        **getters("factory", "address"),
        "getFactoryState()": view(FACTORY_STATE),
        f"getPortStatus({SPEC})": view((SNAPSHOT,)),
        "getPortsBatch(address[])": view((f"{SUMMARY}[]",)),
        "getAddressProfile(address)": view(PROFILE),
    },
}

EVENTS = {
    "PortRegistry": {f"PortAnnounced(address,bytes32,{SPEC})": (True, True, False)},
    "PortFactory": {
        "TokenSet(address)": (True,),
        f"PortActivated(address,bytes32,{SPEC},uint128,uint256)": (True, True, False, False, False),
    },
    "Port": {
        "Burst(uint8,uint256,uint256[],address,uint256)": (True, False, False, True, False),
        "Cancelled(uint8,uint256,address,uint256)": (False, False, True, False),
        "Refunded(uint8,uint256,address,uint256)": (False, False, True, False),
        "Swept(address,address,uint256)": (True, True, False),
    },
    "PortLens": {},
    "KeeperExecutor": {},
}

ERRORS = {
    name + "()" for name in (
        "ZeroPriceCap BudgetTooSmall Underfunded LatchMissing NotDue BelowFloor Ended BadSecret TokenAlreadySet "
        "UnauthorizedSetter UnauthorizedFactory UnauthorizedCallback InvalidToken InvalidSpec DuplicateLegToken "
        "DeadlineNotReached SweepNotAllowed NativeTransferFailed"
    ).split()
}


def canonical(parameter):
    kind = parameter["type"]
    if not kind.startswith("tuple"):
        return kind
    return "(" + ",".join(map(canonical, parameter["components"])) + ")" + kind[5:]


def signature(item):
    return item["name"] + "(" + ",".join(map(canonical, item["inputs"])) + ")"


class PublicAbiTest(unittest.TestCase):
    def test_explicit_protocol_functions_only_and_no_administrator_methods(self):
        for contract, expected in FUNCTIONS.items():
            with self.subTest(contract=contract):
                abi = artifact(contract)["abi"]
                actual = {
                    signature(item): (item["stateMutability"], tuple(map(canonical, item["outputs"])))
                    for item in abi if item["type"] == "function"
                }
                self.assertEqual(actual, expected)
                self.assertFalse(any(item["type"] in ("receive", "fallback") for item in abi))

    def test_events_and_indexed_positions(self):
        for contract, expected in EVENTS.items():
            with self.subTest(contract=contract):
                actual = {}
                for item in artifact(contract)["abi"]:
                    if item["type"] == "event":
                        self.assertFalse(item["anonymous"])
                        actual[signature(item)] = tuple(parameter["indexed"] for parameter in item["inputs"])
                self.assertEqual(actual, expected)

    def test_error_set(self):
        self.assertEqual(
            {signature(i) for contract in FUNCTIONS if contract != "KeeperExecutor" for i in artifact(contract)["abi"] if i["type"] == "error"},
            ERRORS,
        )


    def test_selectors_names_and_constructors(self):
        order_fields = ("version chainId recipient refundTo inputToken minDepositTotal maxDepositTotal feeBudgetTotal "
                        "execFeePerSlice cancelOrRefundFee slices stepDownBps intervalSec deadline cancelHash nonce legs")
        leg_fields = "token weightBps maxPriceX36 fee1 tickSpacing1 hooks1 fee2 tickSpacing2 hooks2"
        snapshot_fields = ("port salt deployed isPort status done slices usdgBalance activePrincipal minDepositTotal "
                           "maxDepositTotal activatedAt lastBurstAt nextDueAt deadline specValid expired latchRequired "
                           "latchSatisfied nextRequiredOuts")
        summary_fields = ("port deployed isPort status done slices usdgBalance activePrincipal nextDueAt deadline "
                          "lastBurstAt recipient refundTo")
        for contract, functions in FUNCTIONS.items():
            built = artifact(contract)
            self.assertEqual(built["methodIdentifiers"],
                             {sig: keccak(text=sig)[:4].hex() for sig in functions})
            ctor, = [x for x in built["abi"] if x["type"] == "constructor"]
            self.assertEqual(ctor["stateMutability"], "nonpayable")
            self.assertEqual([canonical(i) for i in ctor["inputs"]], {
                "Port": ["address"] * 3, "PortFactory": ["address"] * 3 + ["uint256"]
            }.get(contract, ["address"]))
            for item in built["abi"]:
                for arg in item.get("inputs", []) + item.get("outputs", []):
                    if canonical(arg) == SPEC:
                        self.assertEqual([c["name"] for c in arg["components"]], order_fields.split())
                        self.assertEqual([c["name"] for c in arg["components"][-1]["components"]], leg_fields.split())
                    if canonical(arg) in (SNAPSHOT, SUMMARY + "[]"):
                        expected = snapshot_fields if canonical(arg) == SNAPSHOT else summary_fields
                        self.assertEqual([c["name"] for c in arg["components"]], expected.split())
        self.assertEqual([signature(x) for x in artifact("KeeperExecutor")["abi"] if x["type"] == "error"], ["NotOwner()"])
        for sig in sorted(ERRORS | {"NotOwner()"}):
            self.assertEqual("0x" + keccak(text=sig)[:4].hex(),
                             subprocess.check_output(["cast", "sig", sig], cwd=ROOT, text=True).strip())

    def test_consumer_event_reconstruction(self):
        rows = forge_logs("testConsumerLogs")
        self.assertEqual([k for k, _ in rows], ["actors"] + ["event"] * 8)
        f, r, latch, usdg, receiver, refund, keeper, executor = decode(["address"] * 8, bytes.fromhex(rows[0][1]))
        events = [decode(["address", "bytes32[]", "bytes"], bytes.fromhex(raw)) for _, raw in rows[1:]]
        ids = {keccak(text=sig): sig.split("(")[0] for group in EVENTS.values() for sig in group}
        self.assertEqual([ids[t[0]] for _, t, _ in events], [
            "TokenSet", "PortAnnounced", "PortActivated", "Burst", "Cancelled", "Swept", "PortActivated", "Refunded"
        ])
        def actor(word):
            return decode(["address"], word)[0]

        emitter, topics, data = events[0]
        self.assertEqual((emitter, actor(topics[1]), data), (f, latch, b""))
        emitter, topics, data = events[1]
        announced, = decode([SPEC], data)
        first = actor(topics[1])
        self.assertEqual((emitter, topics[2]), (r, keccak(encode([SPEC], [announced]))))
        for i, principal, excess in ((2, 13_900_000, 1), (6, 13_924_210, 0)):
            emitter, topics, data = events[i]
            order, actual, returned = decode([SPEC, "uint128", "uint256"], data)
            self.assertEqual((emitter, topics[2]), (f, keccak(encode([SPEC], [order]))))
            self.assertEqual(order[:5], (2, 4663, receiver, refund, usdg))
            self.assertEqual((actual, returned), (principal, excess))
            self.assertEqual(order[14], keccak(keccak(text="synthetic cancellation test")))
            if i == 2:
                self.assertEqual((first, announced), (actor(topics[1]), order))
            else:
                second = actor(topics[1])
                self.assertNotEqual(first, second)
        emitter, topics, data = events[3]
        self.assertEqual((emitter, int.from_bytes(topics[1], "big"), actor(topics[2])), (first, 1, executor))
        spent, amounts, fee = decode(["uint256", "uint256[]", "uint256"], data)
        self.assertEqual((spent, amounts, fee), (6_950_000, (6_950_000,), 50_000))
        for i, p, count, returned in ((4, first, 1, 6_950_000), (7, second, 0, 13_924_210)):
            emitter, topics, data = events[i]
            self.assertEqual((emitter, actor(topics[1])), (p, keeper))
            self.assertEqual(decode(["uint8", "uint256", "uint256"], data), (count, returned, 50_000))
        emitter, topics, data = events[5]
        self.assertEqual((emitter, actor(topics[1]), actor(topics[2]), decode(["uint256"], data)),
                         (first, usdg, refund, (100,)))


if __name__ == "__main__":
    unittest.main()
