export const abi = [
  {
    "type": "function",
    "name": "getAddressProfile",
    "inputs": [
      {
        "name": "target",
        "type": "address",
        "internalType": "address"
      }
    ],
    "outputs": [
      {
        "name": "codeSize",
        "type": "uint256",
        "internalType": "uint256"
      },
      {
        "name": "isEip7702",
        "type": "bool",
        "internalType": "bool"
      },
      {
        "name": "delegateTarget",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "hypeBalance",
        "type": "uint256",
        "internalType": "uint256"
      },
      {
        "name": "usdcBalance",
        "type": "uint256",
        "internalType": "uint256"
      },
      {
        "name": "dmaBalance",
        "type": "uint256",
        "internalType": "uint256"
      }
    ],
    "stateMutability": "view"
  },
  {
    "type": "function",
    "name": "getFactoryState",
    "inputs": [],
    "outputs": [
      {
        "name": "token",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "tokenSetter",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "latchThreshold",
        "type": "uint256",
        "internalType": "uint256"
      },
      {
        "name": "portImpl",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "usdc",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "poolManager",
        "type": "address",
        "internalType": "address"
      }
    ],
    "stateMutability": "view"
  },
  {
    "type": "function",
    "name": "getPortStatus",
    "inputs": [
      {
        "name": "spec",
        "type": "tuple",
        "internalType": "struct PublicOrderSpec",
        "components": [
          {
            "name": "recipient",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "refundTo",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "inputToken",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "principalTotal",
            "type": "uint128",
            "internalType": "uint128"
          },
          {
            "name": "feeBudgetTotal",
            "type": "uint128",
            "internalType": "uint128"
          },
          {
            "name": "execFeePerSlice",
            "type": "uint128",
            "internalType": "uint128"
          },
          {
            "name": "cancelOrRefundFee",
            "type": "uint128",
            "internalType": "uint128"
          },
          {
            "name": "slices",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "intervalSec",
            "type": "uint32",
            "internalType": "uint32"
          },
          {
            "name": "deadline",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "cancelHash",
            "type": "bytes32",
            "internalType": "bytes32"
          },
          {
            "name": "nonce",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "legs",
            "type": "tuple[]",
            "internalType": "struct Leg[]",
            "components": [
              {
                "name": "token",
                "type": "address",
                "internalType": "address"
              },
              {
                "name": "weightBps",
                "type": "uint16",
                "internalType": "uint16"
              },
              {
                "name": "minOutPerSlice",
                "type": "uint128",
                "internalType": "uint128"
              },
              {
                "name": "fee1",
                "type": "uint24",
                "internalType": "uint24"
              },
              {
                "name": "tickSpacing1",
                "type": "int24",
                "internalType": "int24"
              },
              {
                "name": "hooks1",
                "type": "address",
                "internalType": "address"
              },
              {
                "name": "fee2",
                "type": "uint24",
                "internalType": "uint24"
              },
              {
                "name": "tickSpacing2",
                "type": "int24",
                "internalType": "int24"
              },
              {
                "name": "hooks2",
                "type": "address",
                "internalType": "address"
              }
            ]
          }
        ]
      }
    ],
    "outputs": [
      {
        "name": "result",
        "type": "tuple",
        "internalType": "struct PortLens.PortSnapshot",
        "components": [
          {
            "name": "port",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "salt",
            "type": "bytes32",
            "internalType": "bytes32"
          },
          {
            "name": "deployed",
            "type": "bool",
            "internalType": "bool"
          },
          {
            "name": "isPort",
            "type": "bool",
            "internalType": "bool"
          },
          {
            "name": "status",
            "type": "uint8",
            "internalType": "enum Port.Status"
          },
          {
            "name": "state",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "done",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "slices",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "usdcBalance",
            "type": "uint256",
            "internalType": "uint256"
          },
          {
            "name": "requiredTotal",
            "type": "uint256",
            "internalType": "uint256"
          },
          {
            "name": "activatedAt",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "lastBurstAt",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "nextDueAt",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "deadline",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "specValid",
            "type": "bool",
            "internalType": "bool"
          },
          {
            "name": "latchRequired",
            "type": "bool",
            "internalType": "bool"
          },
          {
            "name": "latchSatisfied",
            "type": "bool",
            "internalType": "bool"
          }
        ]
      }
    ],
    "stateMutability": "view"
  },
  {
    "type": "function",
    "name": "getPortsBatch",
    "inputs": [
      {
        "name": "ports",
        "type": "address[]",
        "internalType": "address[]"
      }
    ],
    "outputs": [
      {
        "name": "summaries",
        "type": "tuple[]",
        "internalType": "struct PortLens.PortSummary[]",
        "components": [
          {
            "name": "port",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "isPort",
            "type": "bool",
            "internalType": "bool"
          },
          {
            "name": "status",
            "type": "uint8",
            "internalType": "enum Port.Status"
          },
          {
            "name": "done",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "slices",
            "type": "uint8",
            "internalType": "uint8"
          },
          {
            "name": "usdcBalance",
            "type": "uint256",
            "internalType": "uint256"
          },
          {
            "name": "nextDueAt",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "deadline",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "lastBurstAt",
            "type": "uint64",
            "internalType": "uint64"
          },
          {
            "name": "recipient",
            "type": "address",
            "internalType": "address"
          },
          {
            "name": "refundTo",
            "type": "address",
            "internalType": "address"
          }
        ]
      }
    ],
    "stateMutability": "view"
  }
] as const;
