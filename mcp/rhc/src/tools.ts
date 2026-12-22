import { randomBytes } from "node:crypto";
import { constants } from "node:fs";
import { lstat, mkdir, open, realpath, unlink } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { z } from "zod";
import { compare, fields, market } from "./routes.js";
import { type Context } from "./rpc.js";
import { address, allocate, budget, calldata, chainId, check, deposit, hex, minimumDeposit, normalize, priceX36,
  slice, specType, ToolError, tuple, uint, usdg, validateSchedule, type Leg, type Spec } from "./spec.js";
import { status, trace } from "./trace.js";
import { keccak256, toHex, type Address, type Hex } from "./viem.js";
import { predict } from "./rpc.js";

const addr = z.string().regex(/^0x[\da-fA-F]{40}$/);
const decimal = z.string().regex(/^(0|[1-9]\d*)(\.\d+)?$/).max(160);
const listSchema = z.strictObject({ token: addr.optional(), offset: z.int().nonnegative().optional(),
  limit: z.int().min(1).max(100).optional() });
const quoteSchema = z.strictObject({ token: addr, amount: decimal, routeId: z.string().optional(),
  targetPrice: decimal.optional() });
const compileSchema = z.strictObject({
  recipient: addr, refundTo: addr.optional(), maxDeposit: decimal, minDeposit: decimal.optional(),
  toleranceBps: z.union([z.literal(0), z.literal(100), z.literal(200)]).optional(),
  slices: z.int().min(1).max(24).optional(), stepDownBps: z.int().min(0).max(2000).optional(),
  intervalSec: z.int().min(0).max(4294967295).optional(), deadline: z.string().regex(/^\d{1,20}$/).optional(),
  execFee: decimal.optional(), closeFee: decimal.optional(), feeBudget: decimal.optional(),
  legs: z.array(z.strictObject({ token: addr, targetPrice: decimal, routeId: z.string().optional(),
    weightBps: z.int().min(1).max(10000).optional() }))
    .min(1).max(10),
  ticketFile: z.string().min(1).max(4096).optional(),
});
const traceSchema = z.strictObject({ address: addr, spec: z.record(z.string(), z.unknown()).optional() });
const cancelSchema = z.strictObject({ ticket: z.record(z.string(), z.unknown()) });
const ticketSchema = z.strictObject({ version: z.literal(2), chainId: z.literal(chainId), port: addr,
  cancelSecret: z.string(), spec: z.record(z.string(), z.unknown()) });

type Ticket = { version: 2, chainId: 4663, port: Address, cancelSecret: Hex, spec: Spec };

async function save(file: string, ticket: Ticket) {
  const path = resolve(file), dir = dirname(path);
  check(typeof process.getuid === "function", "unsafe_ticket_path");
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const stat = await lstat(dir);
  check(stat.isDirectory() && stat.uid === process.getuid() && (stat.mode & 0o777) === 0o700 &&
    await realpath(dir) === dir, "unsafe_ticket_path");
  const fd = await open(path, constants.O_WRONLY | constants.O_CREAT | constants.O_EXCL | constants.O_NOFOLLOW, 0o600)
    .catch(() => { throw new ToolError("ticket_create_failed"); });
  try {
    await fd.chmod(0o600);
    await fd.writeFile(JSON.stringify(ticket) + "\n", "utf8");
    await fd.sync();
  } catch {
    await unlink(path).catch(() => undefined);
    throw new ToolError("ticket_write_failed");
  } finally { await fd.close(); }
}

async function compile(ctx: Context, args: z.output<typeof compileSchema>) {
  const recipient = address(args.recipient), refundTo = address(args.refundTo ?? recipient);
  const slices = args.slices ?? 1, intervalSec = args.intervalSec ?? 0, stepDownBps = args.stepDownBps ?? 0;
  validateSchedule(slices, stepDownBps, intervalSec);
  const deadline = uint(args.deadline ?? ctx.head.timestamp + 86400, 64);
  check(deadline > ctx.head.timestamp, "expired");
  const execFee = deposit(args.execFee ?? "0.05"), closeFee = deposit(args.closeFee ?? "0.05");
  const least = budget(slices, execFee, closeFee);
  const fees = args.feeBudget === undefined ? least : deposit(args.feeBudget);
  check(fees >= least, "budget_too_small");
  const tokens = args.legs.map(l => address(l.token));
  check(new Set(tokens).size === tokens.length && !tokens.includes(usdg), "invalid_token");
  const share = Math.floor(10000 / tokens.length);
  const auto = args.legs.every(l => l.weightBps === undefined);
  const weights = args.legs.map((l, i) => auto ? (i + 1 === tokens.length ? 10000 - share * i : share) :
    l.weightBps ?? 0);
  check(args.minDeposit === undefined || args.toleranceBps === undefined, "ambiguous_range");
  const maximum = deposit(args.maxDeposit);
  const minimum = args.minDeposit === undefined ?
    minimumDeposit(maximum, fees, slices, weights, args.toleranceBps ?? 100) : deposit(args.minDeposit);
  check(minimum >= minimumDeposit(maximum, fees, slices, weights, 10000) && minimum <= maximum, "invalid_range");
  const inputs = allocate((maximum - fees) / BigInt(slices), weights);
  const data = await market(ctx);
  const legs: Leg[] = [], quotes = [];
  for (const [i, token] of tokens.entries()) {
    const id = args.legs[i].routeId;
    const sweep = await compare(ctx, data.routes, token, inputs[i], id === undefined ? undefined : hex(id, 32));
    check(sweep.route, "no_quote");
    const cap = priceX36(args.legs[i].targetPrice, sweep.decimals);
    legs.push({ ...fields(sweep.route), token, weightBps: weights[i], maxPriceX36: String(cap) });
    quotes.push(sweep);
  }
  const cancelSecret = toHex(randomBytes(32));
  const spec = normalize({
    version: 2, chainId, recipient, refundTo, inputToken: usdg, minDepositTotal: String(minimum),
    maxDepositTotal: String(maximum), feeBudgetTotal: String(fees), execFeePerSlice: String(execFee),
    cancelOrRefundFee: String(closeFee), slices, stepDownBps, intervalSec, deadline: String(deadline),
    cancelHash: keccak256(cancelSecret), nonce: String(randomBytes(8).readBigUInt64BE()), legs,
  });
  const { port, salt, initHash } = await predict(ctx, spec);
  const view = await status(ctx, port, spec);
  check(view.state === "AWAITING_DEPOSIT" && !view.deployed, "port_in_use");
  await ctx.rpc.canonical(ctx.head);
  const ticket: Ticket = { version: 2, chainId, port, cancelSecret, spec };
  if (args.ticketFile) await save(args.ticketFile, ticket);
  return {
    order: { port, salt, initHash, spec },
    deposit: { minimum: String(minimum), maximum: String(maximum), minPrincipal: String(minimum - fees),
      maxPrincipal: String(maximum - fees), feeBudget: String(fees), executionFee: String(execFee), closeFee: String(closeFee),
      profitabilityGuaranteed: false },
    latch: { required: view.latchRequired, satisfied: view.latchSatisfied, token: ctx.token,
      threshold: ctx.d.latchThreshold },
    stages: Array.from({ length: slices }, (_, i) => ({
      slice: i + 1, atMinimum: slice(spec, minimum - fees, i), atMaximum: slice(spec, maximum - fees, i),
    })),
    quotes, snapshot: data.meta, observed: ctx.head,
    announcement: { to: ctx.d.registry, value: "0", data: calldata("announce", specType, [tuple(spec)]) },
    ...(args.ticketFile ? { ticketFile: args.ticketFile } : { privateTicket: ticket }),
  };
}

async function cancel(ctx: Context, input: z.output<typeof cancelSchema>) {
  check(input.ticket.version === 2 && input.ticket.chainId === chainId, "wrong_chain_or_version");
  const ticket = ticketSchema.parse(input.ticket);
  const s = normalize(ticket.spec), port = address(ticket.port), secret = hex(ticket.cancelSecret, 32);
  check(keccak256(secret) === s.cancelHash, "bad_secret");
  const row = await status(ctx, port, s);
  check(row.cancellable, "ended");
  return {
    port, observed: ctx.head, expected: { refundTo: s.refundTo, refundRaw: row.closeReturn, callerFeeRaw: row.closeFee },
    privateCall: { to: ctx.d.factory, value: "0", chainId,
      data: calldata("cancel", specType + ",bytes32", [tuple(s), secret]) },
    submitted: false, publicOnSubmission: true,
  };
}

function tool<T extends z.ZodObject>(name: string, description: string, schema: T,
  run: (ctx: Context, args: z.output<T>) => Promise<unknown>) {
  const { $schema, ...inputSchema } = z.toJSONSchema(schema);
  return { definition: { name, description, inputSchema },
    call: (ctx: Context, args: unknown) => run(ctx, schema.parse(args) as z.output<T>) };
}

export const tools = [
  tool("dma_list_routes", "List USDG and ETH routes, pool keys and 100 USDG quotes with their age.", listSchema,
    async (ctx, args) => {
      const file = await market(ctx);
      const token = args.token && address(args.token);
      const routes = file.routes.filter(r => !token || token === r.token);
      const start = args.offset ?? 0;
      return { meta: file.meta, selection: file.selection, total: routes.length, offset: start,
        routes: routes.slice(start, start + (args.limit ?? 40)) };
    }),
  tool("dma_quote_route", "Compare net output for a USDG decimal amount. Optional targetPrice is USDG per token.",
    quoteSchema, async (ctx, args) => {
      const input = deposit(args.amount);
      const current = await compare(ctx, (await market(ctx)).routes, address(args.token), input,
        args.routeId === undefined ? undefined : hex(args.routeId, 32));
      const cap = args.targetPrice === undefined ? undefined : priceX36(args.targetPrice, current.decimals);
      return { ...current, requiredOutRaw: cap ? String((input * 10n ** 36n + cap - 1n) / cap) : null };
    }),
  tool("dma_compile_port", "Build an order and save its private cancellation ticket. Use decimal strings for USDG " +
    "amounts and targetPrice per token. Deadline is Unix seconds. Choose minDeposit or toleranceBps. " +
    "Use stepDownBps for a ladder and intervalSec for scheduled buys. The optional routeId fixes a leg's path.",
    compileSchema, compile),
  tool("dma_trace", "Read a wallet or port at one block. Include spec for an unannounced port.", traceSchema,
    async (ctx, args) => trace(ctx, address(args.address), args.spec)),
  tool("dma_build_cancel_calldata", "Check a private ticket and build unsigned calldata. Submission makes its secret public.",
    cancelSchema, cancel),
];
