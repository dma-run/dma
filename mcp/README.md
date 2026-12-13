# @dma-run/mcp

An MCP server that lets an agent price, compile and read dma buy orders on Elysium, and hand the user a cancel key, without holding a key of its own.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="readme/agent-loop-dark.png">
  <img src="readme/agent-loop-light.png" width="100%" alt="An agent speaks MCP over stdio to five tools: dma_list_routes (routes and recorded quotes), dma_quote_route (V4Quoter, floor per leg), dma_compile_port (port, spec, CancelTicket), dma_trace (address profile or port status) and dma_build_cancel_calldata (unsigned cancel call). dma_compile_port splits its result in two: a PublicOrderSpec that anyone may hold and announce, and a CancelTicket written to a 0600 file for the user only. On Elysium 99901: PortRegistry.announce (optional, any caller), the user's wallet sending exactUsdcToSend to the port, any keeper calling activate and burst to the recipient, port state read through PortLens with eth_call, and the cancel signed by the user in their own wallet. dma_trace only reads; dma_build_cancel_calldata returns to and data with nothing signed. The RPC methods are eth_chainId, eth_blockNumber, eth_getBlockByNumber, eth_call and eth_getCode, over IPv4.">
</picture>

## Wire a client

Build the server from a checkout of this repository. It needs Node 20 or later, npm and `jq`. From the repository root:

```sh
cd mcp
# the four addresses from the public deployment record
jq '{chainId, factory: .addresses.PortFactory, impl: .addresses.Port,
     registry: .addresses.PortRegistry, lens: .addresses.PortLens}' \
  ../contracts/deployments/99901.json > deployment.json
npm ci && npm run build
# checks the chain, the four contracts and the route data
DMA_DEPLOYMENT="$PWD/deployment.json" node dist/server.js doctor
# prints the client configuration
node dist/server.js init
```

A checkout build has no deployment built in: the server reads the four addresses from a JSON file on every tool call and every `doctor` run, so that file must stay readable at the path in `DMA_DEPLOYMENT`. Without it, `doctor` fails on `Deployment code`, and `dma_compile_port`, `dma_trace` and `dma_build_cancel_calldata` answer `Deployment is not configured.`

`init` prints the same JSON for Claude Code (`.mcp.json`), Claude Desktop (`claude_desktop_config.json`) and Cursor (`.cursor/mcp.json`), with `command` and `args` set to the absolute paths of the Node binary running `init` and of `dist/server.js`. `init` omits `DMA_DEPLOYMENT`; add it under `env`, also as an absolute path, so the client passes it on every start. With the paths shortened to `/path/to`:

```json
{
  "mcpServers": {
    "dma-mcp": {
      "command": "/path/to/node",
      "args": [
        "/path/to/dma/mcp/dist/server.js"
      ],
      "env": {
        "DMA_DEPLOYMENT": "/path/to/dma/mcp/deployment.json"
      }
    }
  }
}
```

and for Codex (`config.toml`):

```toml
[mcp_servers."dma-mcp"]
command = "/path/to/node"
args = ["/path/to/dma/mcp/dist/server.js"]
env = { DMA_DEPLOYMENT = "/path/to/dma/mcp/deployment.json" }
```

`doctor` prints one row per check and exits 1 if any fails: `Chain` (99901), `Latest block`, `Deployment code` (factory, implementation, registry and lens agree with each other, followed by the hash of the 45-byte clone runtime) and `Route data` (how many routes, at which block).

## Five calls

USDC inputs are decimals (`"25"`, `"0.05"`). `minOutPerSlice`, `deadline` and `nonce` are integer strings, in base units or seconds. Amounts come back as `{raw, formatted}`, block numbers and times as strings, and each call reads the chain at a single block.

| Tool | Input | Returns |
|---|---|---|
| `dma_list_routes` | `query?` (address, symbol or name), `hooks?` `any` \| `none` \| `only`, `minN24?` (swaps in 24 h), `limit?` 1–50, default 20 | `routes[]` with pool key, decimals, 24 h swaps and HYPE volume, quotes at 1, 5, 25, 100 and 500 USDC; `head`, `asOf` |
| `dma_quote_route` | `legs[1..10]` of `{token, weightBps?, fee2?, tick2?, hooks2?}`, `principalUsdc`, `slices` 1–24, `tolerancePct?` default 2 | `blockNumber`; per leg `inputPerSlice`, `quote` from the V4Quoter (`null` when it reverts) and `minOutPerSlice` = quote less the tolerance |
| `dma_compile_port` | `recipient`, `refundTo?` (defaults to recipient), `legs[]` of `{token, weightBps, minOutPerSlice, fee2?, tick2?, hooks2?}`, `principalUsdc`, `slices`, `intervalSec` (≥ 60 when slices > 1), `execFeeUsdc?` 0.05, `cancelFeeUsdc?` 0.05, `deadline?` or `graceSec?` 86,400, `nonce?`, `ticketFile?` | `spec`, `encoded` and `encodedBytes`, `salt`, `initCodeHash`, `port`, `exactUsdcToSend`, `announceCalldata`, `latchRequired`, and either `cancelTicket.cancelSecret` or the `ticketFile` path |
| `dma_trace` | `address`, or `spec` | for an address: `classification` (`EOA`, `CONTRACT` or `7702`), HYPE, USDC and `$DMA` balances, and the port summary when the code is a dma clone; for a spec: the port, `status`, `state`, `done`, balances against `requiredTotal`, `nextDueAt`, `deadline`, and whether the `$DMA` latch is required and met |
| `dma_build_cancel_calldata` | `spec`, `cancelTicket` (the secret, or `{cancelSecret}`) | `to`, `data` for `Port.cancel` or, before deployment, `PortFactory.cancel`; `keeperFee` and `refund` at the current balance; an ended order returns `Order has already ended.` |

`dma_compile_port` sets the fee budget to the smallest value the contracts accept, `max(n·e, (n−1)·e + c)`, so `exactUsdcToSend` is the principal plus that budget. The port changes with every new cancel secret. With `ticketFile`, the secret is written to a new file with mode 0600 in a 0700 folder and the reply carries only the path; an existing file is never overwritten.

Reading the first mainnet port, one slice of 5.00 USDC that filled on 11 December 2026:

`tools/call` with `{"name": "dma_trace", "arguments": {"address": "0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230"}}` returns, as `structuredContent`:

```json
{
  "address": "0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230",
  "classification": "CONTRACT",
  "codeSize": "45",
  "isEip7702": false,
  "delegateTarget": null,
  "hypeBalance": { "raw": "0", "formatted": "0" },
  "usdcBalance": { "raw": "0", "formatted": "0" },
  "dmaBalance": { "raw": "0", "formatted": "0" },
  "port": {
    "port": "0xfE56dc0D8d4b825bD4F4B32D17e7c30579c5B230",
    "isPort": true,
    "status": "COMPLETED",
    "done": 1,
    "slices": 1,
    "usdcBalance": { "raw": "0", "formatted": "0" },
    "nextDueAt": "0",
    "deadline": "1797074224",
    "lastBurstAt": "1796988482",
    "recipient": "0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea",
    "refundTo": "0xBDe4F1E586Bd161024563e3D2373353B6a5F14Ea"
  }
}
```

A malformed call, such as `dma_trace` with neither `address` nor `spec`, returns `isError: true` and the text `Invalid input.`

## Point it elsewhere

| Variable | Default | Use |
|---|---|---|
| `DMA_DEPLOYMENT` | none | a JSON file `{chainId, factory, impl, registry, lens}`, such as `mcp/deployment.json` from [Wire a client](#wire-a-client) |
| `DMA_DATA_URL` | `https://dma.run/data/site_data.json` | route data over HTTP |
| `DMA_DATA_FILE` | none | route data from a local file, used before `DMA_DATA_URL` |
| `DMA_RPC_URL` | `https://rpc.elysium.kinetiq.xyz` | first RPC |
| `DMA_RPC_FALLBACK` | `https://elysium.drpc.org` | tried after the first |

Each RPC is called over IPv4 with `User-Agent: dma` and must report chain id 99901. Rate limits and server errors are retried three times; an empty or `null` answer is an error, never a zero.

## What it never touches

The server uses five RPC methods: `eth_chainId`, `eth_blockNumber`, `eth_getBlockByNumber`, `eth_call` and `eth_getCode`. It cannot send a transaction or sign anything, and it reads no wallet file. Funding a port, announcing it and signing a cancel happen in the user's own wallet. The tools are defined in [src/tools.ts](src/tools.ts); the contracts and the rest of dma are at [https://github.com/dma-run/dma](https://github.com/dma-run/dma).
