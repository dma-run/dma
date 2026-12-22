# dma

A buy order on Robinhood Chain that lives at the hash of its own terms: `PublicOrderSpecV2` fixes a price cap for every slice, the range of deposits it accepts, its deadline and both destinations. CREATE2 folds that struct into a 20-byte port, and one USDG transfer to the port arms it.

[![sourcify](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsourcify.dev%2Fserver%2Fv2%2Fcontract%2F4663%2F0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2&query=%24.match&label=sourcify&style=flat-square&labelColor=24282B&color=1447E6)](https://repo.sourcify.dev/4663/0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2)
[![npm](https://img.shields.io/npm/v/%40dma-run%2Fmcp?label=%40dma-run%2Fmcp&style=flat-square&labelColor=24282B&color=1447E6)](https://www.npmjs.com/package/@dma-run/mcp)
[![solc 0.8.30](https://img.shields.io/badge/solc-0.8.30-6B6860?style=flat-square&labelColor=24282B)](contracts/rhc/foundry.toml)
[![license MIT](https://img.shields.io/badge/license-MIT-6B6860?style=flat-square&labelColor=24282B)](LICENSE)

| Part | Value |
|---|---|
| Chain | Robinhood Chain, ID `4663`, ETH for gas |
| Input | USDG, 6 decimals, [`0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168`](https://robin.etherscan.io/address/0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168) |
| Order | `PublicOrderSpecV2`, 608 bytes plus 288 per leg, 1–24 slices, 1–10 legs |
| Port | EIP-1167 clone, 45 bytes of code, one per order |
| Venue | Uniswap v4 `PoolManager`, one `unlock` per slice |
| Factory | [`0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2`](https://robin.etherscan.io/address/0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2) |
| Pages | [dma.run](https://dma.run) · [Docs](https://dma.run/#docs) · [X](https://x.com/dma_run) |

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/dma-port-20-dark.png">
  <img src=".github/readme/dma-port-20-light.png" width="100%" alt="PORT-20, the address map of one recorded order. Twenty-eight 32-byte words list the encoded spec by byte offset, field and value: version 2, chainId 4663, recipient, refundTo, USDG as the input, a deposit window of 13.86 to 14.00 USDG, a fee budget of 0.05, one slice, a deadline, the cancel hash, a nonce, and one NVDA leg with its price cap and pool key. All 896 bytes run down a blue bus into keccak256, which gives the salt. CREATE2 hashes 85 bytes, 0xff, the factory, the salt and the hash of the init code, and keeps the last 20. They are the port, A8 e1 52 04 10 92 cE 6f C6 81 48 3b 46 C2 E8 Cd d9 CE 4e 61. The order was recorded on a fork and the port must never be funded.">
</picture>
</p>

## 896 bytes in, 20 out

The factory hashes `abi.encode(spec)` for the CREATE2 salt. The 55-byte init code starts with a 10-byte prefix that returns the 45-byte clone. The address changes only with the spec, the factory or the `Port` implementation. [`predictPort`](contracts/rhc/src/PortFactory.sol#L56-L59) answers on chain, and [`computePort`](contracts/rhc/src/PortSpecLib.sol#L57-L60) is the whole derivation:

```solidity
function computePort(address factory, address implementation, bytes32 orderSalt) internal pure returns (address) {
    bytes32 hash = keccak256(abi.encodePacked(hex"ff", factory, orderSalt, keccak256(cloneInit(implementation))));
    return address(uint160(uint256(hash)));
}
```

`cast` gets the same bytes from the test vectors, offline:

```sh
V=contracts/rhc/test/fixtures/orders.json
SALT=$(cast keccak "$(jq -r '.vectors[0].encoded' $V)")
cast create2 --deployer "$(jq -r .factory $V)" --salt "$SALT" \
  --init-code-hash "$(jq -r .initHash $V)"
jq -r '.vectors[0].port' $V
```

```text
0x218869d8838c158753569dB33352C2954B7b367e
0x218869d8838c158753569dB33352C2954B7b367e
```

| Words | Fields | What they settle |
|---|---|---|
| 1–2 | `version`, `chainId` | `2` and `4663`. The same terms for any other chain hash to another address |
| 3–5 | `recipient`, `refundTo`, `inputToken` | where bought tokens go, where every return goes, and USDG as the only input |
| 6–10 | `minDepositTotal`, `maxDepositTotal`, `feeBudgetTotal`, `execFeePerSlice`, `cancelOrRefundFee` | the arrivals the port accepts and the most it can spend on callers |
| 11–14 | `slices`, `stepDownBps`, `intervalSec`, `deadline` | how many buys, how far the cap drops on each, how long between them, and when buying stops |
| 15–16 | `cancelHash`, `nonce` | the hash of a secret only the CancelTicket holds, and a number that separates equal orders |
| 19–27 | `legs[0]` | token, weight, `maxPriceX36` and two pool keys. Each further leg adds nine words |

The port has no code until someone calls the factory. USDG can sit at the address before that, and [`PortRegistry.announce`](contracts/rhc/src/PortRegistry.sol#L16-L21) publishes the spec so a keeper can find it. It moves nothing.

## Price caps and the deposit window

A price is raw USDG per raw token, scaled by 10³⁶. For a target of $p$ USDG per whole token with $d$ decimals:

$$\text{maxPriceX36} = \left\lfloor \frac{p \cdot 10^{42}}{10^{d}} \right\rfloor$$

Slice $i$ counts from zero. Its cap falls in equal steps from the first one, and a leg that spends $u$ raw USDG needs at least $r$ raw tokens back:

$$\text{cap}_i = \left\lfloor \frac{\text{maxPriceX36} \cdot (10000 - i \cdot \text{stepDownBps})}{10000} \right\rfloor \qquad r_i = \left\lceil \frac{u \cdot 10^{36}}{\text{cap}_i} \right\rceil$$

The cap rounds down and the requirement rounds up, so a filled slice pays $u / r \le \text{cap}_i / 10^{36}$ in exact integers. [`priceCap` and `requiredOut`](contracts/rhc/src/PortSpecLib.sol#L147-L155):

```solidity
function priceCap(uint256 initial, uint256 index, uint256 step) internal pure returns (uint256) {
    uint256 factor = BPS - index * step;
    return (initial / BPS) * factor + (initial % BPS) * factor / BPS;
}

function requiredOut(uint256 input, uint256 initial, uint256 index, uint256 step) internal pure returns (uint256) {
    // A validated leg spends 1..uint128.max. The scaled numerator fits in 248 bits.
    return 1 + (input * 1e36 - 1) / priceCap(initial, index, step);
}
```

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/dma-cap-n-dark.png">
  <img src=".github/readme/dma-cap-n-light.png" width="100%" alt="CAP-N, a three-rung NVDA order recorded on a fork. Top: a deposit window from 297.15 to 300.15 USDG. 299.60 arrived, the fee budget takes 0.15 and the remaining activePrincipal of 299.45 splits into inputs of 99.816666, 99.816666 and 99.816668. Middle: three channels cut down from caps of 133.9900, 131.3102 and 128.6304 USDG per NVDA, 200 bps apart. The first rung paid 133.8231 and received 0.745885246790 against 0.744956086275 required. The second paid 131.0194 and received 0.761846576388 against 0.760159271709. The third stays empty: the market stands at 131.2572, above its cap, and burst() reverts BelowFloor. Bottom: after cancel, 199.633332 bought plus 0.15 for three calls plus 99.816668 to refundTo equals 299.60.">
</picture>
</p>

The same order in raw units, as the receipts hold it:

| Slice | Input | Cap, X36 | Required | Received |
|---|---:|---:|---:|---:|
| 0 | `99816666` | `133990000000000000000000000` | `744956086275095157` | `745885246790478286` |
| 1 | `99816666` | `131310200000000000000000000` | `760159271709280772` | `761846576388606076` |
| 2 | `99816668` | `128630400000000000000000000` | `775995938751648133` | none |

Slice 0 ran inside `activateAndBurst` for 615,021 gas and slice 1 inside `burst` for 215,122. Slice 2 was quoted `760466384163255368`, so `burst` reverts with `0x4e7e2916` and the deposit stays.

**The window.** [`activate`](contracts/rhc/src/PortFactory.sol#L61-L82) reads the port's balance once. Below `minDepositTotal` it reverts `Underfunded`. Above `maxDepositTotal` it sends the excess to `refundTo` in the same call. In between it fixes `activePrincipal = balance − feeBudgetTotal`, and that number never changes again. A withdrawal that arrives a few cents short still activates at the same caps if it meets the minimum.

**The budget.** With $n$ slices, $e$ per slice and $c$ for a cancel or a refund, a spec is valid only if

$$\text{feeBudgetTotal} \ge \max(n \cdot e,\ (n - 1) \cdot e + c)$$

That covers the two longest ways an order can run, so callers are paid from the budget and the principal goes to swaps or back.

**The remainders.** [`slicePrincipal`](contracts/rhc/src/PortSpecLib.sol#L137-L140) gives every slice `⌊principal / n⌋` and the last one whatever is left. Each leg except the last gets `⌊slice × weightBps / 10,000⌋`. The last leg gets the remainder. No unit stays behind.

**The schedule.** `stepDownBps` is at most 2,000 and `(n − 1) × stepDownBps` must stay under 10,000. With more than one slice, either the step is at least 50 bps or `intervalSec` is at least 60. A ladder may therefore run with no interval, several rungs in one block, each in its own `burst()`.

## Inside one unlock

`burst()` opens a single [`PoolManager.unlock`](contracts/rhc/src/Port.sol#L142-L162), swaps every leg, sends each token from the pool to the recipient and pays the manager the slice's USDG at the end.

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/dma-unlock-dark.png">
  <img src=".github/readme/dma-unlock-light.png" width="100%" alt="UNLOCK, one recorded slice of 5.00 USDG across three legs. The port sends 2.50 into USDG to NVDA in one hop, where USDG is currency0. It sends 1.50 through USDG to ETH and then ETH to WEIGHTS, where address zero is currency0 in both pools. It sends 1.00 into USDG to SPY in one hop, where USDG is currency1. Each leg's net receipt is checked against its floor and all three clear it by 2.04 percent: 0.019684684672 NVDA, 80.56085120464 WEIGHTS and 0.001454207936 SPY. The tokens go straight to the recipient. The port settles 5.00 USDG once, after the last leg. A leg under its floor reverts BelowFloor and every swap is undone with it.">
</picture>
</p>

`tickSpacing1` chooses the path of a leg:

| `tickSpacing1` | Path | Pool keys |
|---|---|---|
| `0` | USDG → token | one, from `fee2`, `tickSpacing2`, `hooks2`. `fee1` and `hooks1` must be zero |
| above `0` | USDG → ETH → token | two. ETH is native, `address(0)`, and never leaves the manager |

[`_swap`](contracts/rhc/src/Port.sol#L184-L204) compares the two addresses to order the key and to set `zeroForOne`. USDG sorts below NVDA and above SPY, so both directions appear in the plate. The whole input must be consumed. A partial fill reverts.

A key with `fee = 0` is valid, and the hook in it may still charge for the swap. Pools opened by Pons V3 work that way. `V4Quoter` already reports the output after that cost, and so does the port's own check, which compares the recipient's balance before and after ([`_swapLeg`](contracts/rhc/src/Port.sol#L164-L182)):

```solidity
uint256 beforeBalance = IERC20(token).balanceOf(recipient);
manager.take(token, recipient, output);
uint256 afterBalance = IERC20(token).balanceOf(recipient);
if (afterBalance < beforeBalance) revert BelowFloor();
received = afterBalance - beforeBalance;
if (received < need) revert BelowFloor();
```

### The latch

An order with one slice and one leg never reads `$DMA`. A ladder, a schedule or a basket is checked once, inside [`activate`](contracts/rhc/src/PortFactory.sol#L71-L76):

```solidity
if (PortSpecLib.latchRequired(spec)) {
    address latchToken = token;
    if (latchToken == address(0) || IERC20(latchToken).balanceOf(spec.recipient) < latchThreshold) {
        revert LatchMissing();
    }
}
```

The order then runs to its end on that one read, whatever the balance does later. Cancel, refund and sweep never look.

This factory has no token linked: `token()` is zero. An order with one slice and one leg runs as it is. A ladder, schedule or basket reverts `LatchMissing` at activation, and its deposit can still be cancelled or refunded.

### Status

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/dma-status-dark.png">
  <img src=".github/readme/dma-status-light.png" width="100%" alt="STATUS, the states of a port. An address with no code goes to ACTIVE through activate, or to IDLE when a settlement call has to make the clone first. IDLE can also activate. From ACTIVE, each burst loops back to ACTIVE, once per slice, and the last burst leads to COMPLETED. Cancel, which needs the secret, leads from IDLE or ACTIVE to CANCELLED. Refund, open to anyone from the deadline, leads from IDLE or ACTIVE to REFUNDED. Money has three destinations: the recipient gets bought tokens and nothing else, refundTo gets every other unit that leaves, and the caller gets the fee the spec fixed. Sweeping USDG is closed while ACTIVE. Other tokens and ETH can be swept to refundTo in any state.">
</picture>
</p>

| Call | Who | When | USDG moves |
|---|---|---|---|
| `PortFactory.activate(spec)` | anyone | before the deadline, deposit at least `minDepositTotal`, latch met | excess to `refundTo` |
| `Port.burst()` | anyone | `ACTIVE`, due, before the deadline | the slice to `PoolManager`, `execFeePerSlice` to the caller. The last slice also clears the rest to `refundTo` |
| `PortFactory.cancel(spec, secret)` | whoever holds the secret | until the order ends | `cancelOrRefundFee` to the caller, the rest to `refundTo` |
| `PortFactory.refund(spec)` | anyone | from the deadline | the same |
| `PortFactory.sweep(spec, asset)` | depends on the balance | any state for other assets, never for USDG while `ACTIVE` | all of it to `refundTo`, no fee |

`cancel`, `refund` and `sweep` work on an address that has no code yet. The factory makes the clone first, then settles it. An idle order holding no more than `cancelOrRefundFee` pays no fee at all. Until the deadline, a deposit above that fee but short of the window can be swept only by `refundTo`, so nobody can send it back while you are topping it up.

## Five runtimes, rebuilt

| Contract | Address | Runtime | Source |
|---|---|---:|---|
| `PortFactory` | [`0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2`](https://robin.etherscan.io/address/0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2) | 6,981 B | [`PortFactory.sol`](contracts/rhc/src/PortFactory.sol) |
| `Port` | [`0x3ea7D50D1c639137c60b7816aa48aAFc1Fa058af`](https://robin.etherscan.io/address/0x3ea7D50D1c639137c60b7816aa48aAFc1Fa058af) | 11,994 B | [`Port.sol`](contracts/rhc/src/Port.sol), the code every clone runs |
| `PortRegistry` | [`0x03Db886839305D3cee0fbCDe01ad17B96Ea2bbAc`](https://robin.etherscan.io/address/0x03Db886839305D3cee0fbCDe01ad17B96Ea2bbAc) | 3,974 B | [`PortRegistry.sol`](contracts/rhc/src/PortRegistry.sol) |
| `PortLens` | [`0x88cB4Ef5009C216C12154E053C95E14e62Fabe11`](https://robin.etherscan.io/address/0x88cB4Ef5009C216C12154E053C95E14e62Fabe11) | 12,302 B | [`PortLens.sol`](contracts/rhc/src/PortLens.sol), reads only |
| `KeeperExecutor` | [`0xA88D57735cB488921745c2c8b8276da10A1c5d5c`](https://robin.etherscan.io/address/0xA88D57735cB488921745c2c8b8276da10A1c5d5c) | 2,480 B | [`KeeperExecutor.sol`](contracts/rhc/src/KeeperExecutor.sol), one keeper's own |

Deployed from block `142,079,140`. [`deployment.json`](deployment.json) holds these addresses with their code hashes, and its ID is the SHA-256 of the other fields:

```text
0xed63f54dbf688080b8bd5ebd3d54f2672fc15e33ab56ad608a114021d479f5ae
```

[`verify_bytes.py`](contracts/rhc/script/verify_bytes.py) compiles the nine source files, writes each contract's immutables into the offsets the compiler reports, and compares the result with `eth_getCode`, metadata included. It also checks the code of USDG, `PoolManager`, `StateView`, `V4Quoter` and `Multicall3`, and reads every link between the contracts at one block. It needs Python 3.11 and solc 0.8.30, and it only sends reads:

```sh
pip install -r contracts/rhc/script/requirements.txt
python3 contracts/rhc/script/verify_bytes.py \
  --deployment deployment.json \
  --deployment-id 0xed63f54dbf688080b8bd5ebd3d54f2672fc15e33ab56ad608a114021d479f5ae \
  --rpc https://rpc.mainnet.chain.robinhood.com --solc solc
```

It exits 0 only if all checks pass. On failure it exits 1 and reports the reason. For a runtime mismatch, `firstDifference` is the zero-based offset of the first differing byte.

Four reads by hand. `getPortsBatch` answers for each address with its deployed and isPort flags, status, done, slices, USDG balance, principal, next due time, deadline, last burst, recipient and `refundTo`:

```sh
RPC=https://rpc.mainnet.chain.robinhood.com
cast call 0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2 'token()(address)' --rpc-url $RPC
cast call 0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2 'tokenSetter()(address)' --rpc-url $RPC
cast call 0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2 'latchThreshold()(uint256)' --rpc-url $RPC
ROW='(address,bool,bool,uint8,uint8,uint8,uint256,uint128,uint64,uint64,uint64,address,address)'
cast call 0x88cB4Ef5009C216C12154E053C95E14e62Fabe11 "getPortsBatch(address[])(${ROW}[])" \
  '[0x5Bc3e9aC159E8a1B9b19CeF1eA664104340fDfC2]' --rpc-url $RPC
```

The last one passes the factory itself, so `isPort` comes back `false`. Put a port there to read an order.

### Tests

```sh
mkdir -p contracts/lib/forge-std contracts/lib/openzeppelin-contracts
curl -sL https://github.com/foundry-rs/forge-std/archive/refs/tags/v1.13.0.tar.gz \
  | tar -xz --strip-components=1 -C contracts/lib/forge-std
curl -sL https://github.com/OpenZeppelin/openzeppelin-contracts/archive/refs/tags/v5.5.0.tar.gz \
  | tar -xz --strip-components=1 -C contracts/lib/openzeppelin-contracts
cd contracts/rhc
forge test --no-match-path 'test/fork/*' --fuzz-seed 0x4663
```

```text
Ran 9 test suites in 4.74s (8.69s CPU time): 42 tests passed, 0 failed, 0 skipped (42 total tests)
```

The invariant run makes 4,096 calls, and after each one it compares every deposit with what was bought, paid, returned and left in the port. Ten more tests run against the real pools on a pinned Robinhood Chain fork: NVDA, SPY and MU in one hop, WEIGHTS in two, a mixed basket, a ladder with a cancel, and three `fee = 0` hook pools. They need the public RPC and the Python packages above. If that RPC drops a read the run stops with an error, and you can start it again:

```sh
python3 script/fork.py --fresh
cd ../..
```

## Keepers and agents

Anyone may run an order. `activate` and `burst` take no permission, and each burst pays its caller `execFeePerSlice` in USDG. `KeeperExecutor` is the version for one keeper: [`activateAndBurst`](contracts/rhc/src/KeeperExecutor.sol#L27-L34) starts an order and fills its first slice in a single transaction. If that slice is short of its floor, the activation and the clone roll back with it and the deposit waits where it was.

[`keeper/rhc`](keeper/rhc) indexes announced ports and watches their pools:

```sh
pip install -r keeper/rhc/requirements.txt
python3 -m keeper.rhc run --deployment deployment.json --state ./keeper-state \
  --rpc https://rpc.mainnet.chain.robinhood.com
```

One `Multicall3` call reads every watched pool each 5 seconds. A port becomes a job when its price comes within 1.5% of the cap, or once a minute if a hook sets that pool's cost. The job is then simulated against current state, and it has to repay its gas 1.1 times over. `BelowFloor` sends a port back to watching, with no pause. Run like this, the keeper holds no key. It prints the call it would make:

```json
{"event":"decision","kind":"activate","done":0,"reason":"would_submit","backoff":false}
```

With `once` in place of `run` it makes a single pass and exits. `--send` signs and submits through the official RPC. It needs `--wallet`, `--pass-fd` and `--daily-wei`. `--submit-to-fork` does the same on a loopback fork.

Gas, from receipts on a fork at block 139,077,397:

| Call | Legs | Gas |
|---|---:|---:|
| `PortRegistry.announce` | 1 | 57,668 |
| `PortRegistry.announce` | 10 | 180,893 |
| `KeeperExecutor.activateAndBurst`, one hop | 1 | 688,297 |
| `PortFactory.activate` | 1 | 457,290 |
| `PortFactory.activate` | 10 | 1,346,671 |
| `Port.burst`, one leg through ETH | 3 | 460,593 |
| `Port.cancel`, after activation | 1 | 80,470 |
| `PortFactory.cancel`, before activation | 1 | 458,101 |

Agents get the same orders through [`mcp/rhc`](mcp/rhc), an MCP server with five tools. It compiles a spec and its port, quotes routes, traces a port and builds cancellation calldata. It keeps no key and sends nothing.
The package is [`@dma-run/mcp`](https://www.npmjs.com/package/@dma-run/mcp).

## When a call reverts

| Selector | Error | Where the USDG is | What moves it on |
|---|---|---|---|
| `0xe1a8ca9e` | `Underfunded` | at the port, short of `minDepositTotal` | send the difference, cancel, or sweep from `refundTo` |
| `0x6439a2ab` | `LatchMissing` | at the port, not activated | `latchThreshold` raw units of `$DMA` at the recipient, or a cancel |
| `0x4e7e2916` | `BelowFloor` | at the port, slice not counted, no fee paid | a better price before the deadline |
| `0x47a2375f` | `NotDue` | at the port | `lastBurstAt + intervalSec` |
| `0x66ec4ee6` | `DeadlineNotReached` | at the port | the deadline, or a cancel with the secret |
| `0xe1dcd597` | `BadSecret` | at the port | the CancelTicket saved for this port |
| `0x00b5509b` | `SweepNotAllowed` | at the port | `burst`, `cancel` or `refund`, depending on the state |
| `0x477383f3` | `Ended` | at `refundTo`, or expired and waiting | `refund` after a deadline, `sweep` for a late arrival |
| `0x9f85411f` | `InvalidSpec` | still yours if the port was never funded | a spec inside the limits above |

Four things follow from the rules and are worth knowing before you fund a port.

- A cap bounds the price. It does not set a time. A keeper reads pools every few seconds, so a quote can dip under a cap and recover between two reads, and a thin pool can leave a slice waiting until the deadline.
- The check is on the net receipt. A token that charges on transfer counts that charge against its own floor, and a token that refuses the recipient stops every slice. The deposit then leaves by cancel or refund.
- The secret becomes public when the cancel is sent. By then it can only end that one order, with the return going to the `refundTo` the spec already fixed. Even without the ticket, anyone can call `refund` at or after the deadline.
- USDG that arrives after activation is never swapped. The last burst, a cancel or a refund returns it, and `sweep` returns whatever lands after the end.

## License

[MIT](LICENSE)
