# dma

Spot buy schedules for Elysium tokens. Each schedule is encoded into the 20-byte CREATE2 address that receives its USDC, and any keeper can carry it out through Uniswap v4.

<p>
  <a href="https://repo.sourcify.dev/99901/0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011"><img alt="sourcify exact match" src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fsourcify.dev%2Fserver%2Fv2%2Fcontract%2F99901%2F0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011&query=%24.match&label=sourcify&color=1447E6&labelColor=101214&style=flat"></a>
  <a href="https://elyscan.live/address/0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011"><img alt="Elysium 99901" src="https://img.shields.io/badge/Elysium-99901-1447E6?style=flat&labelColor=101214"></a>
  <a href="contracts/foundry.toml"><img alt="solc 0.8.30" src="https://img.shields.io/badge/solc-0.8.30-6B6860?style=flat&labelColor=101214"></a>
  <a href="https://www.npmjs.com/package/@dma-run/mcp"><img alt="npm @dma-run/mcp" src="https://img.shields.io/npm/v/@dma-run/mcp?style=flat&color=1447E6&labelColor=101214"></a>
  <a href="LICENSE"><img alt="license MIT" src="https://img.shields.io/badge/license-MIT-6B6860?style=flat&labelColor=101214"></a>
</p>

<table>
<tr><td><b>Site</b></td><td><a href="https://dma.run">dma.run</a></td></tr>
<tr><td><b>Factory</b></td><td><code>0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011</code> · <a href="#deployed-addresses">the four contracts</a></td></tr>
<tr><td><b>Input</b></td><td>USDC <code>0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65</code> · gas in HYPE</td></tr>
<tr><td><b>Agents</b></td><td><a href="mcp/README.md">MCP server</a> · five read and compile tools, no keys</td></tr>
<tr><td><b>Verify</b></td><td><a href="#reproduce-and-verify">build, test and compare the deployed bytes</a></td></tr>
</table>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/bus-overview-dark.png">
  <img src=".github/readme/bus-overview-light.png" width="100%" alt="Reference plate of the dma bus. Three USDC sources (an app wallet, a cold wallet, an exchange withdrawal) feed one transfer into a carbon port block engraved with the address 0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230, a 45-byte EIP-1167 clone at CREATE2(PortFactory, keccak256(abi.encode(spec)), init). A red CancelTicket pin above it is checked as keccak256(secret) == cancelHash. Five staggered burst lanes, one per slice and intervalSec apart, run into the PoolManager.unlock() pillar. One rail carries bought tokens to the recipient, checked as balance difference at least minOutPerSlice; another carries every return (excess, cancel, refund, sweep, unused budget) to refundTo. Any address may call activate, burst and refund and is paid from feeBudgetTotal. The register lists PortFactory, PortRegistry, PortLens and Port.">
</picture>

## Anatomy of a 20-byte port

An order is a `PublicOrderSpec`: the recipient of the tokens, the `refundTo` address for everything that comes back, the USDC principal and fee budget, the schedule (`slices`, `intervalSec`, `deadline`), a `cancelHash`, a `nonce`, and one to ten legs. Each leg names a token, its share of every slice in basis points, its floor `minOutPerSlice`, and the two pools of its route. `PortFactory` derives the address of the order without deploying anything:

```text
salt    = keccak256(abi.encode(spec))                                    # 480 + 288 × legs bytes hashed; 768 for one leg
runtime = 363d3d373d3d3d363d73 ‖ Port ‖ 5af43d82803e903d91602b57fd5bf3   # 45 bytes, EIP-1167
init    = 3d602d80600a3d3981f3 ‖ runtime                                 # 55 bytes
port    = keccak256(0xff ‖ PortFactory ‖ salt ‖ keccak256(init))[12:]    # 20 bytes
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/port-anatomy-dark.png">
  <img src=".github/readme/port-anatomy-light.png" width="100%" alt="Byte map of the first mainnet order. Left: the 768 bytes of abi.encode(PublicOrderSpec) as 24 rows of 32 cells, one row per word, filled cells for non-zero bytes, with the offset, field and value of every word: recipient and refundTo 0xBDe4…14Ea, inputToken USDC, principalTotal 5.00 USDC, feeBudgetTotal, execFeePerSlice and cancelOrRefundFee 0.05 USDC each, slices 1, intervalSec 0, deadline 1797074224, cancelHash in red, nonce 1796987776, then one 288-byte leg: LiquidV, weightBps 10000, minOutPerSlice 5,663.66794, fee1 3000, tickSpacing1 60, hooks1 0x0, fee2 0x800000, tickSpacing2 200, hooks2 0x6b12…f8EC. Right: salt = keccak256 of those bytes, 0xfb10bdde…18cc5370; the 85-byte CREATE2 preimage 0xff, factory, salt, keccak256(init); the hash with its last 20 bytes kept; the port 0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230. A dashed red line links the cancelHash row to the CancelTicket, a 32-byte cancelSecret kept by the user and never in the spec. Bottom: the 10-byte constructor prefix and the 45-byte runtime, split into calldatacopy and push20, the Port implementation address as the delegatecall target, and delegatecall with return or revert.">
</picture>

Every field is inside the hash. A later deadline, another floor, a new `nonce` or a different `refundTo` gives an unrelated address, so the address a wallet pays is the whole order and nothing else. The address stays an empty account until the order is activated or settled before activation; the clone deployed there is always the same 45 bytes.

[PortSpecLib.sol · L55–L66](https://github.com/dma-run/dma/blob/main/contracts/src/PortSpecLib.sol#L55-L66)

```solidity
function cloneRuntime(address implementation) internal pure returns (bytes memory) {
    return abi.encodePacked(hex"363d3d373d3d3d363d73", implementation, hex"5af43d82803e903d91602b57fd5bf3");
}

function cloneInit(address implementation) internal pure returns (bytes memory) {
    return abi.encodePacked(hex"3d602d80600a3d3981f3", cloneRuntime(implementation));
}

function computePort(address factory, address implementation, bytes32 orderSalt) internal pure returns (address) {
    bytes32 hash = keccak256(abi.encodePacked(hex"ff", factory, orderSalt, keccak256(cloneInit(implementation))));
    return address(uint160(uint256(hash)));
}
```

`cancelHash` is the only trace of the cancel key in the order. The key itself, the 32-byte `cancelSecret` of a CancelTicket, stays with the user. The spec can be published, announced through `PortRegistry.announce(spec)` and handed to any keeper without giving anyone the power to stop it. `cancel(secret)` checks `keccak256(secret) == cancelHash`; even then the USDC it releases goes to `refundTo`.

The factory computes the same address on chain. For the first mainnet order:

```sh
rpc=https://rpc.elysium.kinetiq.xyz
spec='(0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea,0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea,0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65,5000000,50000,50000,50000,1,0,1797074224,0xd3f3ed83bf8307c1d56d758115b9c95e94e96b3cb7def2048e9a1630b4dde2c2,1796987776,[(0xd12609Ddb1CD18280C7C14fB2CB5091CFEa37f2D,10000,5663667940000000000000,3000,60,0x0000000000000000000000000000000000000000,8388608,200,0x6b1216A40B65c83e9c9e18a562C446697B8cf8EC)])'
cast call 0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011 \
  "predictPort((address,address,address,uint128,uint128,uint128,uint128,uint8,uint32,uint64,bytes32,uint64,(address,uint16,uint128,uint24,int24,address,uint24,int24,address)[]))(address,bytes32)" \
  "$spec" --rpc-url $rpc --rpc-headers "User-Agent: dma"
# 0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230
# 0xfb10bddea2a6f73fa2657a07850c1a271d74ff2f16bc5e64b2e5749b18cc5370
```

## Lifecycle: fund, burst, halt

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/readme/slice-ledger-dark.png">
  <img src=".github/readme/slice-ledger-light.png" width="100%" alt="Above: one burst() as one PoolManager.unlock(). The port's slice goes through a USDC to HYPE pool (fee 3000, tick 60), then splits into three legs, HYPE to leg[0], leg[1] and leg[2], each through its own fee2, tick2 and hooks2. Each leg passes a floor gate measured as the recipient's balance difference against minOutPerSlice before tokens arrive; then sync(USDC), the slice transfer and settle(), the keeper fee, and done + 1. A side panel shows one leg below its floor: revert BelowFloor(), the whole unlock unwinds, 0 wei of USDC moved, no fee paid, done unchanged, and the slice waits for a later burst(). Below: feeBudgetTotal at least max(n·e, (n−1)·e + c) and a ledger for 25.25 USDC, five slices of 5.00 and e = c = 0.05, cancelled after k slices: 0/5 gives 0.00 + 0.05 + 25.20, 1/5 gives 5.00 + 0.10 + 20.15, 2/5 gives 10.00 + 0.15 + 15.10, 3/5 gives 15.00 + 0.20 + 10.05, 4/5 gives 20.00 + 0.25 + 5.00 with the budget fully used, and 5/5 completed gives 25.00 + 0.25 + 0.00, each summing to 25.25: bought, keeper fees, and back to refundTo.">
</picture>

| State before | Call | Who may call | State after | Reverts |
|---|---|---|---|---|
| no code, or `IDLE` | `PortFactory.activate(spec)` | anyone | `ACTIVE` | `InvalidSpec` `BudgetTooSmall` `ZeroMinOut` `DuplicateLegToken` `Ended` `LatchMissing` `Underfunded` |
| `ACTIVE` | `Port.burst()` | anyone | `ACTIVE`; `COMPLETED` after the last slice | `Ended` `NotDue` `BelowFloor` |
| no code, `IDLE` or `ACTIVE` | `cancel(secret)` | whoever holds the CancelTicket | `CANCELLED` | `BadSecret` `Ended` |
| no code, `IDLE` or `ACTIVE` | `refund()` | anyone, once `deadline` has passed | `REFUNDED` | `DeadlineNotReached` `Ended` |
| any | `sweep(token)` | anyone | unchanged | `SweepNotAllowed` |

`activate` checks the spec, the deadline and the `$DMA` latch, requires a USDC balance of at least `principalTotal + feeBudgetTotal`, deploys the clone with CREATE2 and sends any excess straight to `refundTo` (`PortActivated` records the whole spec and the excess). A spec announced beforehand is not required: the activation event carries the order on its own.

`burst()` spends one slice, `principalTotal / slices` USDC, and the last slice takes the remainder. The first slice is due at activation, every later one at `lastBurstAt + intervalSec`, so a slice held back by its floor pushes the rest back instead of letting them bunch up. The caller receives `execFeePerSlice`; after the last slice any USDC left in the port goes to `refundTo`.

`cancel` and `refund` close an `IDLE` or `ACTIVE` port. The caller receives `cancelOrRefundFee`; everything else in the port goes to `refundTo`. Before activation the fee is capped by the fee budget and by what the port holds, so cancelling an unfunded address costs nothing and seals it against a late activation. `PortFactory.cancel`, `refund` and `sweep` deploy the clone first when the address has no code yet.

`sweep` sends any token, or native HYPE with `address(0)`, to `refundTo` without a fee. USDC is refused while the order is `ACTIVE`, and in an `IDLE` port whose spec is valid and whose balance covers the order; there the way out is `cancel` or, after the deadline, `refund`.

[Port.sol · L108–L115](https://github.com/dma-run/dma/blob/main/contracts/src/Port.sol#L108-L115)

```solidity
if (status != Status.ACTIVE || block.timestamp >= order.deadline) revert Ended();
if (done != 0 && block.timestamp < uint256(lastBurstAt) + order.intervalSec) revert NotDue();

uint256 amount = PortSpecLib.slicePrincipal(order.principalTotal, order.slices, done);
uint8 slice = ++done;
lastBurstAt = uint64(block.timestamp);
bool finalSlice = slice == order.slices;
if (finalSlice) status = Status.COMPLETED;
```

The fee budget is fixed before any USDC moves. `PortSpecLib` rejects a spec unless

$$\text{feeBudgetTotal} \ge \max\big(n \cdot e,\ (n-1)\cdot e + c\big)$$

with `n = slices`, `e = execFeePerSlice` and `c = cancelOrRefundFee`: the budget pays every slice of a completed order, or every slice but the last plus one cancel or refund. Keeper pay comes only from this budget, never from the principal. With the defaults of the MCP server (`e = c = 0.05 USDC`), an order of five slices of 5.00 USDC takes exactly 25.25 USDC:

| Stopped after | Bought | Keeper fees | Back to `refundTo` | Total |
|---|---:|---:|---:|---:|
| 0 of 5, cancel | 0.00 | 0.05 | 25.20 | 25.25 |
| 1 of 5, cancel | 5.00 | 0.10 | 20.15 | 25.25 |
| 2 of 5, cancel | 10.00 | 0.15 | 15.10 | 25.25 |
| 3 of 5, cancel | 15.00 | 0.20 | 10.05 | 25.25 |
| 4 of 5, cancel | 20.00 | 0.25 | 5.00 | 25.25 |
| 5 of 5, completed | 25.00 | 0.25 | 0.00 | 25.25 |

The fourth row is where both terms of the bound are equal and the budget is used up. `ElysiumForkTest` runs the third row against the real PoolManager on a fork and asserts 10.00 to the PoolManager, 0.15 to the keeper and 15.10 to `refundTo`. Integer division never strands a unit: the last slice takes the remainder of `principalTotal / slices`, and inside a slice the last leg takes what the other legs' `weightBps` shares leave.

[PortSpecLib.sol · L80–L87](https://github.com/dma-run/dma/blob/main/contracts/src/PortSpecLib.sol#L80-L87)

```solidity
function slicePrincipal(uint256 principal, uint256 slices, uint256 index) internal pure returns (uint256) {
    uint256 base = principal / slices;
    return index == slices - 1 ? principal - base * index : base;
}

function weightedAmount(uint256 slice, uint256 weight) internal pure returns (uint256) {
    return slice * weight / BPS;
}
```

The first order on mainnet was one slice and one leg: 5.00 USDC into LiquidV through a dynamic-fee hook pool, with a 0.05 USDC budget.

| Step | Transaction | Block | Gas used |
|---|---|---:|---:|
| USDC transfer from an app wallet to the port, exactly 5.05 | `0x7492cfcf3b58e8f005d2a13f62f6dcb0ddf51b7c96ad1ebe0857b8ee511c64e7` | 22,382,807 | 61,556 |
| `PortRegistry.announce(spec)` | `0x91c36dacab9ec05165a0aae6229b7419e728886baabd09b3ea095a6104b1676e` | 22,384,167 | 53,015 |
| `activate` and the first `burst` in one keeper transaction | `0x1aec39fbd81369f617271892a8160f5e055f9369f7f48e7e9e87455fbee85cca` | 22,384,237 | 662,085 |

In that last transaction 5.00 USDC went to the PoolManager, 0.05 USDC to the keeper, and 5,786.900538897921392894 LiquidV to the recipient against a floor of 5,663.66794. The port ended `COMPLETED` with no USDC left:

```sh
cast call 0x9A5c94E17292Fe3af273c185427Cad4d5Cee2fdb \
  "getPortsBatch(address[])((address,bool,uint8,uint8,uint8,uint256,uint64,uint64,uint64,address,address)[])" \
  "[0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230]" --rpc-url $rpc --rpc-headers "User-Agent: dma"
# port, isPort, status, done, slices, usdcBalance, nextDueAt, deadline, lastBurstAt, recipient, refundTo
# [(0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230, true, 2, 1, 1, 0, 0, 1797074224, 1796988482, 0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea, 0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea)]
```

## On-chain invariants (source excerpts)

The fee bound above, as `PortSpecLib` checks it for `announce` and `activate`:

[PortSpecLib.sol · L103–L105](https://github.com/dma-run/dma/blob/main/contracts/src/PortSpecLib.sol#L103-L105)

```solidity
if (budget < slices * executionFee || budget < (slices - 1) * executionFee + spec.cancelOrRefundFee) {
    return BudgetTooSmall.selector;
}
```

The `$DMA` latch is read once, at activation, and only for an order with more than one slice or more than one leg:

[PortFactory.sol · L61–L66](https://github.com/dma-run/dma/blob/main/contracts/src/PortFactory.sol#L61-L66)

```solidity
if (PortSpecLib.latchRequired(spec)) {
    address latchToken = token;
    if (latchToken == address(0) || IERC20(latchToken).balanceOf(spec.recipient) < latchThreshold) {
        revert LatchMissing();
    }
}
```

One slice and one leg, cancel, refund and sweep never read `$DMA`. An order with 2–24 slices or 2–10 legs activates only if `token()` is set and the recipient holds at least `latchThreshold`, 500,000 `$DMA` (fixed in the constructor), at that moment. No later call reads the token, so the order runs to its end whatever the balance does afterwards. The contracts never move `$DMA`: they read one balance, and that is the token's whole part in them. Nothing is paid to holders, nothing is bought back or burned, and no operator subsidy rides on it.

Each leg is measured where it lands. The tokens are taken straight to the recipient, and the floor is checked on the recipient's balance difference, so a token that charges on transfer counts at what actually arrived:

[Port.sol · L170–L175](https://github.com/dma-run/dma/blob/main/contracts/src/Port.sol#L170-L175)

```solidity
uint256 beforeBalance = IERC20(token).balanceOf(recipient);
manager.take(token, recipient, uint128(tokenOut));
uint256 afterBalance = IERC20(token).balanceOf(recipient);
if (afterBalance < beforeBalance) revert BelowFloor();
received = afterBalance - beforeBalance;
if (received < leg.minOutPerSlice) revert BelowFloor();
```

Closing a port splits its balance between the caller's fee and `refundTo`, and nowhere else:

[Port.sol · L219–L226](https://github.com/dma-run/dma/blob/main/contracts/src/Port.sol#L219-L226)

```solidity
uint256 fee = order.cancelOrRefundFee;
if (previous == Status.IDLE) {
    if (fee > order.feeBudgetTotal) fee = order.feeBudgetTotal;
    if (fee > balance) fee = balance;
}
uint256 returned = balance - fee;
TokenTransfer.send(usdc, caller, fee);
TokenTransfer.send(usdc, order.refundTo, returned);
```

USDC can leave an active order only through a burst, a cancel or a refund:

[Port.sol · L233–L236](https://github.com/dma-run/dma/blob/main/contracts/src/Port.sol#L233-L236)

```solidity
if (asset == usdc && status == Status.ACTIVE) revert SweepNotAllowed();

uint256 amount = asset == address(0) ? address(this).balance : IERC20(asset).balanceOf(address(this));
if (asset == usdc && status == Status.IDLE && specValid && amount >= requiredTotal) revert SweepNotAllowed();
```

The token is set once. The setter clears itself in the same call:

[PortFactory.sol · L41–L46](https://github.com/dma-run/dma/blob/main/contracts/src/PortFactory.sol#L41-L46)

```solidity
function _setToken(address token_) private {
    if (token_ == address(0) || token_ == usdc || token_.code.length == 0) revert InvalidToken();
    token = token_;
    tokenSetter = address(0);
    emit TokenSet(token_);
}
```

## Deployed addresses

Elysium `99901`, created up to block `22347567`. All four contracts are exact matches on Sourcify, creation and runtime bytecode both.

| Contract | Address |
|---|---|
| `PortFactory` | [`0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011`](https://repo.sourcify.dev/99901/0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011) |
| `Port`, the implementation every clone delegates to | [`0x93995bd8B4fE34c9aeB27ecC6A31a611C4004837`](https://repo.sourcify.dev/99901/0x93995bd8B4fE34c9aeB27ecC6A31a611C4004837) |
| `PortRegistry` | [`0xC5B286b32a6F1EA9465729C1eF828B8698fD0666`](https://repo.sourcify.dev/99901/0xC5B286b32a6F1EA9465729C1eF828B8698fD0666) |
| `PortLens` | [`0x9A5c94E17292Fe3af273c185427Cad4d5Cee2fdb`](https://repo.sourcify.dev/99901/0x9A5c94E17292Fe3af273c185427Cad4d5Cee2fdb) |

```text
created by   PortFactory and Port (CREATE, nonce 1)   0x298da4c01ec925bff196f28ae95c7986facf8724f7e329c3e42378d4bed1f738
             PortRegistry                             0x74b26c34f469781d47b88b93cc602f15a333fc7e6a15c85f7217e55da6d585ac
             PortLens                                 0x8b70bdeb1432cdda8da50dc9b2e7d1126cf87e045186b91b911d7a6ea3c429d8
arguments    PortFactory    0xb47c4c8f73f009cc0c0d3f92b388d13e293f0b65, 0xe2e105d3f7209a9da11f83ccf3e7398a753823f1, 0x0000000000000000000000000000000000000000, 500000000000000000000000
             Port           0x54171ad0feabf717137d7b4033e5faab477aa011, 0xb47c4c8f73f009cc0c0d3f92b388d13e293f0b65, 0xe2e105d3f7209a9da11f83ccf3e7398a753823f1
             PortRegistry   0x54171ad0feabf717137d7b4033e5faab477aa011
             PortLens       0x54171ad0feabf717137d7b4033e5faab477aa011
```

| Outside contract | Address |
|---|---|
| USDC (6 decimals), the only input token | `0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65` |
| Uniswap v4 `PoolManager` | `0xE2e105d3F7209A9DA11f83cCf3E7398a753823F1` |

`token()` returns the zero address and the deployer still holds `tokenSetter`. Orders of one slice and one leg, cancels, refunds and sweeps work today. `activate` of an order with more than one slice or leg reverts `LatchMissing` until `setToken` is called once; that call writes `token` and sets `tokenSetter` to the zero address.

## Agent & keeper tooling

`mcp/` is an MCP server for agents: it lists routes, quotes floors through the V4Quoter, compiles a port and its CancelTicket, reads a port's state, and builds an unsigned cancel call. It holds no keys and sends no transactions. [mcp/README.md](mcp/README.md) has the client setup and every tool's inputs.

```sh
npx -y @dma-run/mcp init      # MCP client configuration for Claude Code, Claude Desktop, Cursor and Codex
npx -y @dma-run/mcp doctor    # chain id, the four contracts, the route data
```

From a checkout, with Node 20 or later:

```sh
jq '{chainId, factory: .addresses.PortFactory, impl: .addresses.Port, registry: .addresses.PortRegistry, lens: .addresses.PortLens}' \
  contracts/deployments/99901.json > /tmp/dma-deployment.json
cd mcp && npm ci && npm run build
DMA_DEPLOYMENT=/tmp/dma-deployment.json node dist/server.js doctor
```

`activate`, `burst` and `refund` have no caller check, so any address can run a keeper. `keeper/` is one: every 15 seconds it reads `PortAnnounced`, `PortActivated` and USDC transfers, picks the due calls through `PortLens`, simulates each one first, and sends a call only when its fee covers the gas with a 10% margin. It activates through `KeeperExecutor`, a contract owned by the keeper's own address that runs `activate` and the first `burst` in one transaction, so the first slice of a funded order fills in the block it is activated. [keeper/README.md](keeper/README.md) covers setup and sending.

```sh
pip install --require-hashes -r keeper/requirements.txt
(cd keeper && forge build)
python3 -m keeper plan --state keeper-state --deployment contracts/deployments/99901.json \
  --sender "$KEEPER" --executor "$EXECUTOR"     # one cycle: prints the calls it would send, sends nothing
```

## Reproduce and verify

The tests run from `contracts/` after the pinned dependencies are installed (forge-std and OpenZeppelin at fixed commits, each tree checked against its SHA-256):

```sh
contracts/script/install-deps.sh
cd contracts
forge build
forge test --no-match-contract ElysiumForkTest
# 5 suites, 43 tests passed
forge test --match-contract ElysiumForkTest --fork-url https://rpc.elysium.kinetiq.xyz --fork-block-number 18811000
# 2 tests passed: plain and dynamic-fee hook routes, the 2-of-5 cancel row, 3- and 10-leg baskets, a slice waiting on its floor, refund and sweep
```

The fork test is pinned to block 18,811,000 because it asserts floor refusals against the pool prices of that block.

From the repository root, after `forge build`, the deployed bytes are compared with this checkout: creation input from each creation transaction, runtime code with the immutables filled in, and the constructor arguments in the deployment record.

```sh
python3 contracts/script/verify_bytes.py --deployment contracts/deployments/99901.json --rpc-url https://rpc.elysium.kinetiq.xyz
```

```text
PASS Elysium 99901 deployment bytes
token() 0x0000000000000000000000000000000000000000  tokenSetter() 0x8990db00d556506e25514d9ebca70e7dbdbb951c
PortFactory 18543 creation bytes, 6507 runtime bytes; immutables usdc, poolManager, portImpl, latchThreshold
PortRegistry 3643 creation bytes, 3480 runtime bytes; immutables portFactory
PortLens 10211 creation bytes, 9949 runtime bytes; immutables factory
Port 10941 runtime bytes; immutables factory, usdc, poolManager
```

`--port <address>` adds one line, `Port clone 45 runtime bytes`, when the code at that address is exactly the clone of this `Port`.

The factory's own settings, read directly:

```sh
rpc=https://rpc.elysium.kinetiq.xyz
cast call 0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011 "token()(address)" --rpc-url $rpc --rpc-headers "User-Agent: dma"
cast call 0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011 "tokenSetter()(address)" --rpc-url $rpc --rpc-headers "User-Agent: dma"
cast call 0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011 "latchThreshold()(uint256)" --rpc-url $rpc --rpc-headers "User-Agent: dma"
# 500000000000000000000000 [5e23]
cast call 0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011 "portImpl()(address)" --rpc-url $rpc --rpc-headers "User-Agent: dma"
```

The public RPC answers over IPv4 and expects a `User-Agent` header. Where IPv6 is preferred and stalls, `curl -4` reads the same slot:

```sh
curl -4 -s -A dma -H 'Content-Type: application/json' $rpc \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_call","params":[{"to":"0x54171Ad0FEaBf717137D7B4033e5fAaB477AA011","data":"0xfc0c546a"},"latest"]}'
```

## Boundaries & security

| Edge | What holds |
|---|---|
| Review | No paid third-party security review has been done. The evidence is the test suite above, the fork run, and the byte comparison against the deployed code. |
| Control | `PortFactory` has two writable slots, `token` and `tokenSetter`, both written once by `setToken`. Every clone delegates to one `Port` implementation fixed at deployment, whose guarded functions answer only to the factory or to PoolManager. |
| Floor | `minOutPerSlice` makes a slice revert when any leg would deliver less. It bounds each slice from below and says nothing about the price above that bound. |
| Timing | A slice can run from `lastBurstAt + intervalSec` until `deadline`. Whether and when it runs depends on keepers; nothing in the contracts makes a call happen. |
| Deadline | After `deadline`, `activate` and `burst` revert. The USDC stays in the port until someone calls `refund()`, and that caller is paid `cancelOrRefundFee`. |
| CancelTicket | A lost ticket means no cancel: the order runs, or waits for the refund after its deadline. A leaked ticket lets someone stop the order early; the money still goes only to `refundTo`. |
| Leg tokens | A token that charges on transfer counts at what the recipient received, so the slice reverts if that falls below the floor. A token that refuses transfers to the recipient makes every slice revert until the deadline. |
| Wallet apps | Some wallet apps, fomo among them, may not show every ERC-20 a wallet holds. A bought token can be in the recipient wallet without appearing in such an app. |
| License | MIT, in [LICENSE](LICENSE). |
