# dma keeper

Watches every port on Elysium whose order is public and calls `activate`, `burst` and `refund` when that order's own budget pays for the gas. Anyone can run one; the contracts do not care who calls.

## Each cycle, every 15 seconds

- Reads `PortAnnounced` and `PortActivated` logs for the specs, and USDC `Transfer` logs to see which ports were paid.
- Reads each port through `PortLens` and picks one action:
  - `activate` once the port holds `requiredTotal`, through the executor contract below, so activation and the first slice land in one transaction;
  - `burst` when `nextDueAt` has passed;
  - `refund` after the deadline while the port still holds USDC.
- Simulates every call with `eth_call` and `eth_estimateGas` first. A call that would revert (`NotDue`, `BelowFloor`, `LatchMissing`) is skipped and tried again later.
- Sends at most three transactions per cycle, and no `activate` or `burst` within 30 seconds of a deadline (`--deadline-margin`).

## Whether a call pays

The gas cost in USDC raw units is `ceil(gas × maxFeePerGas × sqrtPriceX96² / 2^192)`, priced from the HYPE/USDC pool's `slot0` read through `StateView`. A call is sent only when `reward × 10 ≥ cost × 11`. The reward is `execFeePerSlice` for `activate` and `burst`, and `cancelOrRefundFee` for `refund`, capped by the budget and by what the port holds. Nothing else in the order can reach a keeper.

## Setup

Python 3.14, Foundry and solc 0.8.30. From the repository root:

```sh
pip install --require-hashes -r keeper/requirements.txt
(cd keeper && forge build)
```

The executor is a small contract owned by your keeper address. Deploy it once with `PortFactory` as its constructor argument, from the address that will send:

```sh
(cd keeper && forge create onchain/KeeperExecutor.sol:KeeperExecutor \
  --constructor-args "$(jq -r .addresses.PortFactory ../contracts/deployments/99901.json)" \
  --rpc-url https://rpc.elysium.kinetiq.xyz --keystore "$KEYSTORE" --broadcast)
```

On start the keeper compares each contract's code hash on chain with the deployment file, and refuses an executor whose code, `owner()` or `factory()` differ from what this checkout builds.

## Commands

Run from the repository root. `--state` is a directory the keeper owns; it holds the port index, the send journal and `status.json`.

```sh
python3 -m keeper plan --state keeper-state --deployment contracts/deployments/99901.json \
  --sender "$KEEPER" --executor "$EXECUTOR"
```

| Command | Does |
|---|---|
| `plan` | one cycle; prints each planned call with its gas limit and fee cap, sends nothing |
| `once` | one cycle; sends with `--send`, otherwise the same as `plan` |
| `run` | a cycle every 15 seconds until stopped |
| `status` | prints the last saved `status.json` |
| `withdraw` | moves USDC or HYPE out of the keeper address, or USDC out of the executor |

`--rpc` sets the read endpoint (default `https://rpc.elysium.kinetiq.xyz`, or `ELYSIUM_RPC_URL`).

## Sending

- `--send` needs `--keystore`, an encrypted JSON keystore, and `--password-fd N`, a file descriptor the password is read from. The password never goes through arguments or the environment.
- Against a remote RPC, sending also needs `--authorize`, `DEPLOYMENT_SHA256` set to the SHA-256 of the deployment file, and `--send-rpc` pointing at a loopback endpoint that forwards signed transactions.
- `withdraw --asset USDC|HYPE` takes `--amount RAW` or `--all`, and `--to` and `--confirm-to` with the same address. Add `--executor-balance` for USDC the executor earned from combined activations.
