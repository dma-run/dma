export const abi = [
  {
    "type": "function",
    "name": "activate",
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
        "name": "port",
        "type": "address",
        "internalType": "address"
      }
    ],
    "stateMutability": "nonpayable"
  },
  {
    "type": "function",
    "name": "cancel",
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
      },
      {
        "name": "secret",
        "type": "bytes32",
        "internalType": "bytes32"
      }
    ],
    "outputs": [
      {
        "name": "port",
        "type": "address",
        "internalType": "address"
      }
    ],
    "stateMutability": "nonpayable"
  },
  {
    "type": "function",
    "name": "portImpl",
    "inputs": [],
    "outputs": [
      {
        "name": "",
        "type": "address",
        "internalType": "address"
      }
    ],
    "stateMutability": "view"
  },
  {
    "type": "function",
    "name": "predictPort",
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
        "name": "port",
        "type": "address",
        "internalType": "address"
      },
      {
        "name": "salt",
        "type": "bytes32",
        "internalType": "bytes32"
      }
    ],
    "stateMutability": "view"
  },
  {
    "type": "function",
    "name": "token",
    "inputs": [],
    "outputs": [
      {
        "name": "",
        "type": "address",
        "internalType": "address"
      }
    ],
    "stateMutability": "view"
  }
] as const;
