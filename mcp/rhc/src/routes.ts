import { z } from "zod";
import { multicall, quoter, readJson, type Context } from "./rpc.js";
import { abi, address, calldata, chainId, check, decode, hex, ToolError, uint, usdg } from "./spec.js";
import { keccak256, zeroAddress, type Address, type Hex } from "./viem.js";

const hash = z.string().transform(x => hex(x, 32));
const currency = z.string().transform(x => address(x, true));
const positive = z.string().regex(/^[1-9]\d{0,77}$/).refine(x => uint(x, 256) > 0n);
const unsigned = z.string().regex(/^(0|[1-9]\d{0,77})$/);
const label = (length: number) => z.string().min(1).max(length).regex(/^[^\p{C}<>&"'\u2028\u2029]+$/u).nullable();

const keySchema = z.strictObject({
  id: hash, currency0: currency, currency1: currency, hooks: currency,
  fee: z.int().min(0).max(16777215), tickSpacing: z.int().min(1).max(8388607),
});
const count = z.int().nonnegative();
const counts = {
  considered: count, inactive: count, candidates: count, quoted: count, omitted: count,
};
const groupSchema = z.strictObject({
  block: z.int().positive(), hash, timestamp: z.int().positive(),
  ttlSec: z.literal(900), expiresAt: z.int().positive(), referenceSqrtPriceX96: positive,
  tokenCount: count, ...counts,
});
const routeSchema = z.strictObject({
  id: hash, token: z.string().transform(x => address(x)), name: label(192), symbol: label(64),
  decimals: z.int().min(0).max(255), kind: z.enum(["direct", "via_eth"]),
  pools: z.array(keySchema).min(1).max(2), preferred: z.boolean(),
  quoteInputRaw: z.literal("100000000"), amountOutRaw: positive, swaps24h: z.int().nonnegative(),
  liquidity: unsigned, sqrtPriceX96: positive, quoteBlock: z.int().positive(), quoteHash: hash,
  quoteGroup: count, quotedAt: z.int().positive(),
  curve: z.array(z.strictObject({ inputRaw: positive, amountOutRaw: positive.nullable() })).length(5).optional(),
});
const fileSchema = z.object({
  meta: z.strictObject({
    kind: z.literal("market"), chainId: z.literal(chainId), version: z.literal(2), deploymentId: hash,
    asOf: z.int().positive(), publishedAt: z.int().positive(), ttlSec: z.literal(900),
    gaps: z.strictObject({ quotes: z.int().nonnegative(), profiles: z.int().nonnegative(), limitedHistory: z.boolean() }),
    head: z.strictObject({ block: z.int().positive(), hash, timestamp: z.int().positive() }),
  }),
  selection: z.literal("max_net_at_100_usdg"), routes: z.array(routeSchema).max(2500),
  quoteGroups: z.array(groupSchema).min(1).max(3500), ...counts,
});
export type Route = z.output<typeof routeSchema>;
type Pool = z.output<typeof keySchema>;

function next(pool: Pool, input: Address) {
  check(pool.currency0 < pool.currency1 && (pool.currency0 === input || pool.currency1 === input), "invalid_route");
  check(pool.id === keccak256(abi("address,address,uint24,int24,address",
    [pool.currency0, pool.currency1, pool.fee, pool.tickSpacing, pool.hooks])), "invalid_pool_id");
  return pool.currency0 === input ? pool.currency1 : pool.currency0;
}

function checkRoute(route: Route) {
  const pools = route.pools;
  const first = pools[0];
  const direct = route.kind === "direct";
  check(route.token !== usdg && pools.length === (direct ? 1 : 2) && route.id === pools.at(-1)?.id, "invalid_route");
  if (!direct) {
    check(next(first, usdg) === zeroAddress && first.fee === 100 && first.tickSpacing === 1 &&
      first.hooks === zeroAddress, "invalid_route");
  }
  check(next(pools[pools.length - 1], direct ? usdg : zeroAddress) === route.token, "invalid_route");
  uint(route.sqrtPriceX96, 160);
  uint(route.liquidity, 128);
}

export async function market(ctx: Context) {
  const file = fileSchema.parse(await readJson(ctx.marketFile, 32 * 1024 * 1024));
  const { meta, routes, selection, quoteGroups } = file;
  check(meta.deploymentId === ctx.d.deploymentId && meta.head.block >= ctx.d.startBlock &&
    meta.head.block <= ctx.head.block && meta.head.timestamp === meta.asOf && meta.asOf <= ctx.head.timestamp,
    "wrong_snapshot");
  await ctx.rpc.canonical(meta.head);
  for (const k of Object.keys(counts) as (keyof typeof counts)[])
    check(file[k] === quoteGroups.reduce((sum, group) => sum + group[k], 0), "incomplete_market");
  check(routes.length === Math.min(file.quoted, 2500) && meta.gaps.quotes === file.omitted &&
    quoteGroups.reduce((n, g) => n + g.tokenCount, 0) <= 3500, "incomplete_market");
  let prev = meta.head;
  for (const g of quoteGroups) {
    check(g.block >= prev.block && g.block <= ctx.head.block && g.timestamp >= prev.timestamp &&
      g.timestamp <= ctx.head.timestamp && g.timestamp + g.ttlSec === g.expiresAt &&
      g.considered === g.inactive + g.candidates && g.candidates === g.quoted + g.omitted &&
      g.tokenCount <= g.considered, "invalid_group");
    uint(g.referenceSqrtPriceX96, 160);
    if (g.block === prev.block)
      check(g.hash === prev.hash && g.timestamp === prev.timestamp, "invalid_group");
    else await ctx.rpc.canonical(g);
    prev = g;
  }
  const seen = new Set<Hex>(), best = new Map<Address, Route>();
  for (const r of routes) {
    checkRoute(r);
    const g = quoteGroups[r.quoteGroup];
    check(g && !seen.has(r.id) && r.quoteBlock === g.block && r.quotedAt === g.timestamp &&
      r.quoteHash === g.hash, "invalid_quote");
    seen.add(r.id);
    const previous = best.get(r.token);
    check(!previous || previous.decimals === r.decimals, "wrong_decimals");
    check(!previous || previous.quoteGroup === r.quoteGroup, "mixed_quotes");
    if (!previous || BigInt(r.amountOutRaw) > BigInt(previous.amountOutRaw) ||
      r.amountOutRaw === previous.amountOutRaw && r.id < previous.id) best.set(r.token, r);
  }
  check(routes.every(r => r.preferred === (best.get(r.token) === r)), "invalid_ranking");
  const ageSec = ctx.head.timestamp - meta.asOf;
  const groups = quoteGroups.map(g => ({ ...g,
    ageSec: ctx.head.timestamp - g.timestamp, stale: ctx.head.timestamp > g.expiresAt }));
  return { meta: { ...meta, ageSec, stale: ageSec > meta.ttlSec, quoteGroups: groups }, selection, routes };
}

export function quoteData(route: Route, amount: bigint) {
  let input: Address = usdg;
  const hops = route.pools.map(p => {
    input = next(p, input);
    return [input, p.fee, p.tickSpacing, p.hooks, "0x"];
  });
  return calldata("quoteExactInput", "(address,(address,uint24,int24,address,bytes)[],uint128)",
    [[usdg, hops, uint(amount, 128)]]);
}

function result(raw: Hex) {
  try {
    if (raw === "0x") return null;
    const [out, gas] = decode("uint256,uint256", raw) as [bigint, bigint];
    return out && gas ? out : null;
  } catch { return null; }
}

async function current(ctx: Context, routes: Route[], amount: bigint): Promise<(bigint | null)[]> {
  const calls = routes.map(route => [quoter, true, quoteData(route, amount)]);
  let rows: [boolean, Hex][];
  try {
    if (routes.length === 1) return [result(await ctx.rpc.call(quoter, quoteData(routes[0], amount), ctx.head))];
    const raw = await ctx.rpc.call(multicall, calldata("aggregate3", "(address,bool,bytes)[]", [calls]), ctx.head);
    rows = decode("(bool,bytes)[]", raw)[0] as [boolean, Hex][];
    check(rows.length === routes.length, "invalid_rpc");
  } catch (error) {
    if (!(error instanceof ToolError) || !["reverted", "call_limit", "response_too_large"].includes(error.message))
      throw error;
    if (routes.length === 1) return [null];
    const half = Math.floor(routes.length / 2);
    return [...await current(ctx, routes.slice(0, half), amount), ...await current(ctx, routes.slice(half), amount)];
  }
  // An expensive earlier hop can leave a later inner call short of gas.
  const amounts = [];
  for (const [i, [ok, data]] of rows.entries()) {
    const output = ok ? result(data) : null;
    amounts.push(output ?? (await current(ctx, [routes[i]], amount))[0]);
  }
  return amounts;
}

export async function compare(ctx: Context, routes: Route[], token: Address, amount: bigint, id?: Hex) {
  check(amount > 0n, "invalid_amount");
  const selected = routes.filter(r => r.token === token && (!id || id === r.id));
  check(selected.length, "route_unavailable");
  check(await ctx.rpc.code(token, ctx.head) !== "0x", "token_unavailable");
  const dec = decode("uint8", await ctx.rpc.call(token, calldata("decimals"), ctx.head))[0];
  check(dec === selected[0].decimals, "wrong_decimals");
  let best: { route: Route, amount: bigint } | undefined;
  const alternatives = [];
  const amounts = [];
  for (let start = 0; start < selected.length; start += 16)
    amounts.push(...await current(ctx, selected.slice(start, start + 16), amount));
  for (const [i, route] of selected.entries()) {
    const out = amounts[i];
    alternatives.push({ id: route.id, kind: route.kind, amountOutRaw: out?.toString() ?? null });
    if (out && (!best || out > best.amount || out === best.amount && route.id < best.route.id))
      best = { route, amount: out };
  }
  return {
    token, decimals: dec, inputRaw: String(amount), alternatives, amountOutRaw: best?.amount.toString() ?? null,
    route: best ? { id: best.route.id, kind: best.route.kind, pools: best.route.pools } : null,
    head: ctx.head,
  };
}

export function fields(route: NonNullable<Awaited<ReturnType<typeof compare>>["route"]>) {
  const [last, first] = [...route.pools].reverse();
  return { fee1: first?.fee ?? 0, tickSpacing1: first?.tickSpacing ?? 0, hooks1: first?.hooks ?? zeroAddress,
    fee2: last.fee, tickSpacing2: last.tickSpacing, hooks2: last.hooks };
}
