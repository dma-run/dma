---
name: dma-mcp
description: Plan a USDC buy on Elysium as one address to pay. Quote the route, compile the port, read it back, and prepare a cancel.
---

# Buying on Elysium through a port

A port is an address computed from the whole order. Paying it exactly `exactUsdcToSend` is the only step that moves money; every tool here only reads or returns unsigned calldata.

## Order of use

1. `dma_list_routes` with a `query` (symbol, name or address) finds the token and its pool. `q` holds quotes at 1, 5, 25, 100 and 500 USDC; `null` means the quoter reverted at that size.
2. `dma_quote_route` with the planned `principalUsdc`, `slices` and `legs` returns, per leg, the quote for one slice and `minOutPerSlice` (2% under by default, `tolerancePct` to change). A `null` quote has no floor; do not compile that leg.
3. `dma_compile_port` with `recipient`, `refundTo`, `intervalSec` and the legs, each with `weightBps` (summing to 10000) and the raw `minOutPerSlice` from step 2. Pass `ticketFile` under a private directory so the cancel secret never enters the conversation.
4. Before anyone pays, show the person `port`, `exactUsdcToSend`, the recipient, `refundTo`, the slices and the deadline. If `latchRequired` is true, the recipient must hold `$DMA` at activation.
5. `dma_trace` with `spec` (before the port has code) or `address` (after) reads where the order is.
6. To end early, `dma_build_cancel_calldata` with the `spec` and the ticket. The returned calldata contains the secret: hand it over only to submit it.

## Reading the results

- Amounts are pairs: `raw` in base units, `formatted` in token units. Compile and floors use `raw`.
- `state` from a spec trace: `COMPILED` (no payment yet), `FUNDED` (enough USDC, waiting for a keeper), `ACTIVE`, `COMPLETED`, `CANCELLED`, `REFUNDED`.
- `done` against `slices` counts executed slices. `nextDueAt` and `deadline` are Unix seconds.
- A slice whose output would land under its floor reverts and the port waits. `ACTIVE` with `nextDueAt` in the past means no slice has cleared since: the pool now gives less than the floor, or no keeper has called.
- After `deadline`, anyone can call `refund()`; the remainder goes to `refundTo`.
- The cancel estimate `refund` is what `refundTo` receives now, after the caller's `keeperFee`.

## Errors worth reading

- `Cancel ticket does not match the order.`: the ticket belongs to a different spec, or the spec was changed after compile.
- `InvalidSpec`: zero `recipient` or `refundTo`, `slices` outside 1–24, `intervalSec` under 60 with more than one slice, or less than one raw USDC unit per slice.
- `ZeroMinOut`, `DuplicateLegToken`: every leg needs a floor above zero and its own token.
- `Order has already ended.`: the port is `COMPLETED`, `CANCELLED` or `REFUNDED`; there is nothing to cancel.
- `latchRequired` with `latchSatisfied` false: activation reverts `LatchMissing` until the recipient holds `latchThreshold()`.

Submit transactions with a separate wallet or client. This server has no key.
