# @dma-run/mcp

[![npm](https://img.shields.io/npm/v/%40dma-run%2Fmcp?label=npm&style=flat-square&labelColor=24282B&color=1447E6)](https://www.npmjs.com/package/@dma-run/mcp) [![node 20+](https://img.shields.io/badge/node-20%2B-6B6860?style=flat-square&labelColor=24282B)](https://nodejs.org) [![license MIT](https://img.shields.io/badge/license-MIT-6B6860?style=flat-square&labelColor=24282B)](https://github.com/dma-run/dma/blob/main/LICENSE)

[dma](https://dma.run) keeps a buy order on Robinhood Chain at a 20-byte address made from the order's own terms. This server lets an agent find a pool, price it, compile an order into that address, follow it, and prepare its cancellation. It reads chain `4663` and answers. Announcing, funding and cancelling are yours to sign.

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/dma-run/dma/main/.github/readme/dma-pinout-dark.png">
  <img src="https://raw.githubusercontent.com/dma-run/dma/main/.github/readme/dma-pinout-light.png" width="100%" alt="dma-mcp drawn as a part with pins. Three pins enter on the left, each on its own wire: DMA_DEPLOYMENT, the manifest you pin; DMA_DATA_FILE, the route snapshot; and DMA_RPC_URL, official or loopback. Five leave on the right. DMA_DEPLOYMENT and DMA_RPC_URL connect to all five. DMA_DATA_FILE connects to dma_list_routes, dma_quote_route and dma_compile_port, and stops before dma_trace and dma_build_cancel_calldata. Inside, each row names what it reads: the file as recorded, V4Quoter, V4Quoter with predictPort, getPortStatus with events, and getPortStatus. The part holds no key, makes no signature and sends nothing. Before any answer it checks chain 4663, the start block and receipt, ten code hashes and fourteen links.">
</picture>
</p>

Version `0.2.0`, executable `dma-mcp`, registry name `run.dma/mcp`, Node 20 or later. The transport is stdio, one JSON-RPC message per line.

## The three pins

| Variable | Who needs it | What it accepts |
|---|---|---|
| `DMA_DEPLOYMENT` | every tool, and startup | a path to the deployment manifest, `version: 2` and `chainId: 4663` |
| `DMA_DATA_FILE` | `dma_list_routes`, `dma_quote_route`, `dma_compile_port` | a path to a market snapshot for the same deployment |
| `DMA_RPC_URL` | optional | `https://rpc.mainnet.chain.robinhood.com` by default, or `http://127.0.0.1:<port>` for a node or fork of your own |

Both files come from the project. The site publishes its routes with a 2,700-second quote window and this server reads a 900-second one, so the second command rewrites those fields. Quote times stay as they were:

```sh
curl -sO https://raw.githubusercontent.com/dma-run/dma/main/deployment.json
curl -s https://dma.run/data/market.json \
  | jq '.meta.ttlSec = 900 | .quoteGroups |= map(.ttlSec = 900 | .expiresAt = .timestamp + 900)' \
  > market.json
```

The snapshot says which pools exist. Prices are asked again on chain at every quote and every compile, so an older file only misses newer pools. `dma_list_routes` marks quotes past their window with `stale: true`. Fetch the file again when you want the current list.

## Register it

```sh
claude mcp add dma \
  -e DMA_DEPLOYMENT="$PWD/deployment.json" -e DMA_DATA_FILE="$PWD/market.json" \
  -- npx -y @dma-run/mcp@0.2.0

codex mcp add dma \
  --env DMA_DEPLOYMENT="$PWD/deployment.json" --env DMA_DATA_FILE="$PWD/market.json" \
  -- npx -y @dma-run/mcp@0.2.0
```

For a client that keeps an `mcpServers` file:

```json
{
  "mcpServers": {
    "dma": {
      "command": "npx",
      "args": ["-y", "@dma-run/mcp@0.2.0"],
      "env": {
        "DMA_DEPLOYMENT": "/path/to/deployment.json",
        "DMA_DATA_FILE": "/path/to/market.json"
      }
    }
  }
}
```

From a checkout of [dma-run/dma](https://github.com/dma-run/dma):

```sh
(
  cd mcp/rhc
  npm ci
  npm run build
  npm test
)
```

Then use `node` with the full path of `mcp/rhc/dist/server.js` as the command. The server has no subcommands and no flags. It reads the manifest, waits on stdin and leaves when stdin closes.

Speak to it directly to see the whole exchange. The `sleep` holds stdin open until the chain has answered:

```sh
( printf '%s\n' \
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"shell","version":"0"}}}' \
    '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"dma_quote_route","arguments":{"token":"0xd0601ce157db5bdc3162bbac2a2c8af5320d9eec","amount":"100"}}}'
  sleep 20 ) \
  | DMA_DEPLOYMENT="$PWD/deployment.json" DMA_DATA_FILE="$PWD/market.json" npx -y @dma-run/mcp@0.2.0 \
  | jq -c 'select(.id == 2).result.structuredContent | {amountOutRaw, kind: .route.kind, block: .head.block}'
```

```json
{"amountOutRaw":"738839691636805195","kind":"direct","block":140440080}
```

An answer is in `structuredContent`. `content` is empty unless the call failed.

## One order, start to finish

These replies were recorded on a fork of Robinhood Chain on 17 December 2026. Fields are left out where the text says so, and no address below should ever be funded.

**Price it.** `dma_quote_route` with 13.95 USDG of NVDA and a target of 138.05 asks `V4Quoter` for every listed path at one block:

```json
{
  "decimals": 18,
  "inputRaw": "13950000",
  "alternatives": [
    {"kind": "via_eth", "amountOutRaw": "103066387293317531"},
    {"kind": "direct", "amountOutRaw": "103147456919033248"}
  ],
  "amountOutRaw": "103147456919033248",
  "requiredOutRaw": "101050344078232525",
  "head": {"block": 140440080, "timestamp": 1797524231}
}
```

The direct pool pays more, and more than the target requires, so this order could fill now. A path whose quote reverts comes back as `null`, which means unknown.

**Compile it.** The same amount and target, with a place for the ticket:

```json
{
  "name": "dma_compile_port",
  "arguments": {
    "recipient": "0x0efd6f43cf7799449e31c466d7df192153aa59f0",
    "refundTo": "0x7c4c56d453062604fb6370e2269846c7aeeea39b",
    "maxDeposit": "14",
    "legs": [
      {"token": "0xd0601ce157db5bdc3162bbac2a2c8af5320d9eec", "targetPrice": "138.05"}
    ],
    "ticketFile": "tickets/order.json"
  }
}
```

```json
{
  "order": {
    "port": "0x7b669702be316e66db415a67f46a9a370f9b2f8c",
    "spec": {"slices": 1, "deadline": "1797610631"}
  },
  "deposit": {"minimum": "13860000", "maximum": "14000000", "feeBudget": "50000"},
  "latch": {"required": false, "satisfied": true},
  "stages": [{
    "slice": 1,
    "atMinimum": {"sliceInput": "13810000", "nextRequiredOuts": ["100036218761318363"]},
    "atMaximum": {"sliceInput": "13950000", "nextRequiredOuts": ["101050344078232525"]}
  }],
  "ticketFile": "tickets/order.json"
}
```

Left out: the rest of `spec`, `salt`, `initHash`, `quotes`, `snapshot`, `observed` and `announcement`. The server filled in a 1% deposit window, a 24-hour deadline and 0.05 USDG for each call. It then asked the factory for the same spec's address and refused to answer if the two had differed.

**Announce and fund it.** `announcement` holds `to`, `value` and `data` for `PortRegistry.announce`. For your own order, submit that call from any wallet so keepers can find it. Once confirmed, send USDG once to your own port within its deposit window. The server does neither.

**Follow it.** `dma_trace` with the port's address. 13.97421 USDG had arrived:

```json
{
  "state": "ARMED",
  "observed": {"block": 140440082},
  "usdgBalance": "13974210",
  "estimatedPrincipal": "13924210",
  "caps": ["138050000000000000000000000"],
  "nextRequiredOuts": ["100863527707352409"],
  "sweepUsdg": "blocked",
  "cancellable": true
}
```

One block later a keeper had activated it and filled the slice:

```json
{
  "state": "COMPLETED",
  "observed": {"block": 140440083},
  "done": 1,
  "activePrincipal": "13924210",
  "usdgBalance": "0",
  "cancellable": false
}
```

Before a port is announced, pass its `spec` too. For any other address the reply is a profile: code size, EIP-7702 delegate, and ETH, USDG and `$DMA` balances.

**Compile a ladder.** Use a new `ticketFile` and add `"slices": 3, "stepDownBps": 200`. `stages` then lists three caps, 100%, 98% and 96% of the target, and `latch.required` becomes `true`: the recipient has to hold `latch.threshold` raw units of `$DMA` when the order is activated. Two or more legs need it as well.

**Cancel it.** `dma_build_cancel_calldata` takes the saved ticket as `ticket`. A separate fork order used `tickets/ladder.json`. It received 299.60 USDG against a maximum of 300.15. After two of its three rungs filled, the server returned this estimate:

```json
{
  "port": "0x17299367ce81a77f126ef12e7c619eb575cded9e",
  "observed": {"block": 140440091},
  "expected": {
    "refundTo": "0x7c4c56d453062604fb6370e2269846c7aeeea39b",
    "refundRaw": "99816668",
    "callerFeeRaw": "50000"
  },
  "submitted": false,
  "publicOnSubmission": true
}
```

Left out: `privateCall`, with `to`, `value`, `chainId` and 932 bytes of `data` for `PortFactory.cancel`. Whoever sends it receives `callerFeeRaw`, and `refundTo` receives the rest.

## Arguments

Amounts and prices are decimal strings, `"13.95"`, never JSON numbers. USDG takes up to six decimals. Pass `slices` and `intervalSec` as JSON integers and `deadline` as a decimal string of Unix seconds. A repeated key, a fraction or an exponent anywhere in a call is refused as `invalid_input` before a tool sees it.

| Tool | Required | Optional |
|---|---|---|
| `dma_list_routes` | | `token`, `offset`, `limit` 1–100, 40 if absent |
| `dma_quote_route` | `token`, `amount` | `routeId`, `targetPrice` |
| `dma_compile_port` | `recipient`, `maxDeposit`, `legs[]` with `token` and `targetPrice` | in a leg: `routeId`, `weightBps`. For the order: `refundTo`, `minDeposit` or `toleranceBps` (0, 100, 200), `slices` 1–24, `stepDownBps` 0–2000, `intervalSec`, `deadline` (string), `execFee`, `closeFee`, `feeBudget`, `ticketFile` |
| `dma_trace` | `address` | `spec` |
| `dma_build_cancel_calldata` | `ticket` | |

Set `weightBps` on every leg for a total of 10,000, or omit all weights for an equal split. The last leg takes the remainder. Without `refundTo`, returns go to the recipient.

`state` in a trace is one of `AWAITING_DEPOSIT`, `UNDERFUNDED`, `LATCH_MISSING`, `ARMED`, `READY`, `WAITING_DUE`, `EXPIRED`, `COMPLETED`, `CANCELLED`, `REFUNDED` or `UNKNOWN`. `statusName` beside it is the contract's own value.

## The ticket

The secret that cancels an order is made inside `dma_compile_port` and exists nowhere else. Pass `ticketFile` and it goes to disk: the folder must be yours with mode `0700`, the file is created with `0600`, and an existing file is never overwritten. Without `ticketFile` the ticket comes back as `privateTicket`, which puts the secret in the model's context. If the ticket is lost, anyone can call `refund` at or after the deadline. The balance after the closing fee goes to `refundTo`.

`dma_build_cancel_calldata` needs the ticket as an argument, so the model does see it then. The site's [cancel page](https://dma.run/#trace-cancel) takes the same file if you would rather keep it out.

## What each call checks first

- The manifest's ID is the SHA-256 of its other fields, and it must still be the one the server started with.
- The chain is `4663`. A manifest recorded on a fork works only with a loopback RPC that serves that fork.
- The factory's creation receipt sits in the manifest's start block, and that block is still canonical.
- The code of ten contracts hashes to known values: the five in the manifest, and USDG, `PoolManager`, `StateView`, `V4Quoter` and `Multicall3`.
- One `Multicall3` read confirms fourteen links between them, from `portImpl()` to `getFactoryState()`.

Everything after that is read at one block. When the answer is ready the server reads that block's header again. If the chain has replaced it, you get `reorg` instead of a mixed answer.

## Errors

A failed call has `isError: true` and one code, in `content` and in `structuredContent.error`. A failed start prints the code to stderr and exits 1.

| Code | Meaning | Do this |
|---|---|---|
| `missing_configuration` | `DMA_DEPLOYMENT` or `DMA_DATA_FILE` is not set | set the path |
| `wrong_chain_or_version` | a manifest, spec or ticket that is not version 2 on chain 4663 | use one that is |
| `wrong_deployment`, `wrong_code`, `wrong_link`, `wrong_start` | the manifest and the chain disagree | fetch `deployment.json` again and compare its ID |
| `invalid_rpc_url` | an endpoint other than the official one or loopback | leave it unset or use `http://127.0.0.1:<port>` |
| `invalid_data` | a field of the wrong type, or a snapshot still at its 2,700-second window | check the argument, or run the `jq` step |
| `wrong_snapshot` | a snapshot from another deployment or a later block | fetch it again |
| `route_unavailable`, `no_quote` | no listed pool for that token, or none that quotes this size | try another size or token |
| `invalid_schedule` | several slices with a step under 50 bps and an interval under 60 seconds, or a ladder that falls to zero | change `stepDownBps` or `intervalSec` |
| `budget_too_small`, `invalid_range`, `deposit_too_small` | the deposit, the window and the fees do not fit together | raise `maxDeposit` or drop the override |
| `ticket_create_failed`, `unsafe_ticket_path` | the ticket file exists, or its folder is shared | name a new file in a `0700` folder |
| `bad_secret`, `port_mismatch`, `ended` | the ticket is not for this order, or the order is over | trace the port |
| `rpc_unavailable`, `reorg` | the endpoint did not answer after four tries, or the block changed | call again |

## License

[MIT](https://github.com/dma-run/dma/blob/main/LICENSE). `dist/viem.js` bundles viem and its dependencies, and `dist/THIRD_PARTY_LICENSES.txt` carries their notices.
