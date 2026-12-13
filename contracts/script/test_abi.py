"""Check the public contract interfaces against the protocol ABI."""
import unittest
from evm import artifact

LEG = "(address,uint16,uint128,uint24,int24,address,uint24,int24,address)"
SPEC = f"(address,address,address,uint128,uint128,uint128,uint128,uint8,uint32,uint64,bytes32,uint64,{LEG}[])"
SNAPSHOT = "(address,bytes32,bool,bool,uint8,uint8,uint8,uint8,uint256,uint256,uint64,uint64,uint64,uint64,bool,bool,bool)"
SUMMARY = "(address,bool,uint8,uint8,uint8,uint256,uint64,uint64,uint64,address,address)"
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
        **getters("usdc poolManager portImpl token tokenSetter", "address"),
        **getters("latchThreshold", "uint256"),
        "setToken(address)": write(),
        f"predictPort({SPEC})": view(("address", "bytes32")),
        f"activate({SPEC})": write("address"),
        f"cancel({SPEC},bytes32)": write("address"),
        f"refund({SPEC})": write("address"),
        f"sweep({SPEC},address)": write("address"),
    },
    "Port": {
        **getters("factory usdc poolManager", "address"),
        **getters("status done", "uint8"),
        **getters("activatedAt lastBurstAt nextDueAt", "uint64"),
        **getters("salt", "bytes32"),
        "getSpec()": view((SPEC,)),
        "burst()": write("uint256[]"),
        "cancel(bytes32)": write(),
        "refund()": write(),
        "sweep(address)": write(),
        f"initializeActive(bytes32,{SPEC})": write("uint256"),
        "initializeIdle(bytes32,address,uint256,uint64,bytes32,uint128,uint128,bool)": write(),
        "cancelFromFactory(bytes32,address)": write(),
        "refundFromFactory(address)": write(),
        "sweepFromFactory(address)": write(),
        "unlockCallback(bytes)": write("bytes"),
    },
    "PortLens": {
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
        f"PortActivated(address,bytes32,{SPEC},uint256)": (True, True, False, False),
    },
    "Port": {
        "Burst(uint8,uint256,uint256[],address,uint256)": (True, False, False, True, False),
        "Cancelled(uint8,uint256,address,uint256)": (False, False, True, False),
        "Refunded(uint8,uint256,address,uint256)": (False, False, True, False),
        "Swept(address,address,uint256)": (True, True, False),
    },
    "PortLens": {},
}

ERRORS = {
    name + "()" for name in (
        "ZeroMinOut BudgetTooSmall Underfunded LatchMissing NotDue BelowFloor Ended BadSecret TokenAlreadySet "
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
            {signature(i) for contract in FUNCTIONS for i in artifact(contract)["abi"] if i["type"] == "error"},
            ERRORS,
        )


if __name__ == "__main__":
    unittest.main()
