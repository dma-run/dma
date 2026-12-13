import { randomBytes } from "node:crypto";
import { lstat, mkdir, open, unlink } from "node:fs/promises";
import { dirname } from "node:path";
import { z } from "zod";
import {
  decodeFunctionResult, encodeFunctionData, getAddress, keccak256, toHex, zeroAddress,
  type Address, type Hex,
} from "./viem.js";
import type { Config } from "./config.js";
import { abi as factoryAbi } from "./contracts/PortFactory.js";
import { abi as registryAbi } from "./contracts/PortRegistry.js";
import { abi as portAbi } from "./contracts/Port.js";
import { abi as lensAbi } from "./contracts/PortLens.js";
import { decimalsAbi, quoterAbi } from "./contracts/uniswap.js";
import { errors, fail } from "./errors.js";
import { Routes } from "./routes.js";
import { Reverted, type Deployment } from "./rpc.js";
import {
  address, amount, bps, bytes32, cloneRuntime, compileBudget, contractSpec, decimalInput, decimalRaw,
  encodeOrder, int24, legAmounts, specSchema, uint8, uint16, uint24, uint32, uint64Text, uint128Max,
  uint128Text, usdc, validateSpec, quoter,
} from "./spec.js";

const routeFields = { token: address, weightBps: uint16.optional(), fee2: uint24.optional(),
  tick2: int24.optional(), hooks2: address.optional() };
const pathLeg = z.strictObject(routeFields);
const listInput = z.strictObject({
  query: z.string().max(250).optional(), hooks: z.enum(["any", "none", "only"]).optional(),
  minN24: z.number().int().nonnegative().optional(), limit: z.number().int().min(1).max(50).optional(),
});
const quoteInput = z.strictObject({
  legs: z.array(pathLeg).min(1).max(10), principalUsdc: decimalInput, slices: uint8,
  tolerancePct: decimalInput.optional(),
});
const compileInput = z.strictObject({
  recipient: address, refundTo: address.optional(),
  legs: z.array(z.strictObject({ ...routeFields, weightBps: uint16, minOutPerSlice: uint128Text })).max(10),
  principalUsdc: decimalInput, slices: uint8, intervalSec: uint32, execFeeUsdc: decimalInput.optional(),
  cancelFeeUsdc: decimalInput.optional(), deadline: uint64Text.optional(), graceSec: uint32.optional(),
  nonce: uint64Text.optional(), ticketFile: z.string().min(1).max(4096).optional(),
});
const traceInput = z.strictObject({ address: address.optional(), spec: specSchema.optional() });
const cancelInput = z.strictObject({ spec: specSchema,
  cancelTicket: z.union([bytes32, z.strictObject({ cancelSecret: bytes32 })]) });
const statuses = ["IDLE", "ACTIVE", "COMPLETED", "CANCELLED", "REFUNDED"];
const states = ["COMPILED", "FUNDED", "ACTIVE", "COMPLETED", "CANCELLED", "REFUNDED"];

type LegRoute = z.output<typeof pathLeg>;

function weights(legs: readonly LegRoute[]) {
  const given = legs.reduce((total, leg) => total + (leg.weightBps ?? 0), 0);
  const missing = legs.filter(leg => leg.weightBps === undefined).length;
  // Only rounding is absorbed by the last leg: explicit weights must already total 10,000 within legs - 1 bps.
  if (missing ? given > Number(bps) : Math.abs(given - Number(bps)) > legs.length - 1) fail(errors.invalidSpec);
  const share = missing ? Math.floor((Number(bps) - given) / missing) : 0;
  let remaining = Number(bps);
  return legs.map((leg, i) => {
    if (i === legs.length - 1) return remaining;
    const value = leg.weightBps ?? share;
    remaining -= value;
    return value;
  });
}

function rawUsdc(value: string | number) {
  const raw = decimalRaw(value, 6);
  if (raw > uint128Max) fail(errors.invalidSpec);
  return raw;
}

function needDeployment(value: Deployment | undefined) {
  if (!value) fail(errors.deployment);
  return value;
}

async function saveTicket(path: string, secret: Hex) {
  const folder = dirname(path);
  try {
    await mkdir(folder, { recursive: true, mode: 0o700 });
    const details = await lstat(folder);
    if (!details.isDirectory() || (details.mode & 0o777) !== 0o700) fail(errors.writeTicket);
    const file = await open(path, "wx", 0o600);
    try {
      await file.chmod(0o600);
      await file.writeFile(JSON.stringify({ cancelSecret: secret }) + "\n");
      await file.close();
    } catch {
      await file.close().catch(() => undefined);
      await unlink(path).catch(() => undefined);
      fail(errors.writeTicket);
    }
  } catch {
    fail(errors.writeTicket);
  }
  return { ticketFile: path };
}

function tool<T extends z.ZodType>(
  name: string, description: string, schema: T, run: (data: z.output<T>) => Promise<object>,
) {
  const { $schema, ...inputSchema } = z.toJSONSchema(schema, { io: "input" });
  return {
    definition: { name, description, inputSchema: { ...inputSchema, type: "object" as const } },
    async call(args: unknown) {
      const parsed = schema.safeParse(args);
      if (!parsed.success) fail(errors.input);
      return run(parsed.data);
    },
  };
}

export function createTools(config: Config) {
  const routes = new Routes(config);

  async function context(requiresDeployment = false, requiresBlock = true) {
    const rpc = config.rpc();
    await rpc.verifyChain();
    const deployment = await config.deployment();
    if (requiresDeployment) needDeployment(deployment);
    const block = requiresBlock ? await rpc.head() : undefined;
    if (deployment) await rpc.checkCode(deployment, block?.number);
    return { rpc, deployment, block };
  }

  async function resolveLegs<T extends LegRoute>(legs: readonly T[], quote: boolean) {
    const incomplete = legs.some(leg => leg.fee2 === undefined || leg.tick2 === undefined || leg.hooks2 === undefined);
    const data = quote || incomplete ? await routes.get() : undefined;
    const hop = data?.hop ?? { fee: 3000, tsp: 60, hooks: zeroAddress };
    const byToken = new Map(data?.routes.map(route => [route.addr, route]));
    const allWeights = weights(legs);
    return legs.map((leg, i) => {
      const row = byToken.get(leg.token);
      const { fee2 = row?.fee, tick2 = row?.tsp, hooks2 = row?.hooks } = leg;
      if (fee2 === undefined || tick2 === undefined || hooks2 === undefined) fail(errors.route);
      return { ...leg, weightBps: allWeights[i], fee1: hop.fee, tick1: hop.tsp, hooks1: hop.hooks,
        fee2, tick2, hooks2, decimals: row?.dec };
    });
  }

  async function readStatus(
    rpc: ReturnType<Config["rpc"]>, spec: z.output<typeof specSchema>, deployment: Deployment, block: Hex,
  ) {
    const data = encodeFunctionData({ abi: lensAbi, functionName: "getPortStatus", args: [contractSpec(spec)] });
    const snapshot = decodeFunctionResult({ abi: lensAbi, functionName: "getPortStatus",
      data: await rpc.call(deployment.lens, data, block) });
    const predicted = encodeOrder(spec, deployment.factory, deployment.impl);
    if (getAddress(snapshot.port) !== predicted.port || snapshot.salt !== predicted.salt ||
        (snapshot.deployed && !snapshot.isPort)) fail(errors.code);
    return snapshot;
  }

  return [
    tool("dma_list_routes", "List active Elysium routes and recent quotes.", listInput, async args => {
      await context(false, false);
      return routes.list(args);
    }),
    tool("dma_quote_route", "Quote a USDC order and estimate each leg's output floor.", quoteInput, async args => {
      const { rpc, block } = await context();
      const principal = rawUsdc(args.principalUsdc);
      if (args.slices < 1 || args.slices > 24) fail(errors.invalidSpec);
      const tolerance = decimalRaw(args.tolerancePct ?? "2", 2);
      if (tolerance > bps) fail(errors.input);
      const legs = await resolveLegs(args.legs, true);
      const inputs = legAmounts(principal / BigInt(args.slices), legs.map(leg => leg.weightBps));
      if (inputs.some(input => input <= 0n) || legs.some(leg => leg.weightBps <= 0 ||
        leg.token === zeroAddress || leg.token === usdc || leg.tick2 <= 0) ||
        new Set(legs.map(leg => leg.token)).size !== legs.length) fail(errors.invalidSpec);
      const results = [];
      for (const [i, leg] of legs.entries()) {
        const { token, weightBps, fee1, tick1, hooks1, fee2, tick2, hooks2 } = leg;
        const data = encodeFunctionData({ abi: quoterAbi, functionName: "quoteExactInput", args: [{
          exactCurrency: usdc, exactAmount: inputs[i], path: [
            { intermediateCurrency: zeroAddress, fee: fee1, tickSpacing: tick1, hooks: hooks1, hookData: "0x" },
            { intermediateCurrency: token, fee: fee2, tickSpacing: tick2, hooks: hooks2, hookData: "0x" },
          ],
        }] });
        let value: bigint | null;
        try {
          [value] = decodeFunctionResult({ abi: quoterAbi, functionName: "quoteExactInput",
            data: await rpc.call(quoter, data, block!.number) });
        } catch (error) {
          if (!(error instanceof Reverted)) throw error;
          value = null;
        }
        let decimals = leg.decimals;
        if (value !== null && decimals === undefined) {
          decimals = decodeFunctionResult({ abi: decimalsAbi, functionName: "decimals", data: await rpc.call(token,
            encodeFunctionData({ abi: decimalsAbi, functionName: "decimals" }), block!.number) });
        }
        results.push({
          token, weightBps, fee2, tick2, hooks2, inputPerSlice: amount(inputs[i], 6),
          quote: value === null ? null : amount(value, decimals!),
          minOutPerSlice: value === null ? null : amount(value * (bps - tolerance) / bps, decimals!),
        });
      }
      return { blockNumber: String(BigInt(block!.number)), legs: results };
    }),
    tool("dma_compile_port", "Compile a port address, public order, and separate cancel ticket.", compileInput, async args => {
      const { deployment: available, block } = await context(true, args.deadline === undefined);
      const deployment = needDeployment(available);
      if ((args.deadline !== undefined && args.graceSec !== undefined) || args.legs.length === 0) fail(errors.invalidSpec);
      const recipient = args.recipient;
      const refundTo = args.refundTo ?? recipient;
      const principal = rawUsdc(args.principalUsdc);
      if (recipient === zeroAddress || refundTo === zeroAddress || args.slices < 1 || args.slices > 24 ||
        (args.slices > 1 && args.intervalSec < 60) || principal < BigInt(args.slices)) fail(errors.invalidSpec);
      const execution = rawUsdc(args.execFeeUsdc ?? "0.05");
      const cancellation = rawUsdc(args.cancelFeeUsdc ?? "0.05");
      const budget = compileBudget(args.slices, execution, cancellation);
      const deadline = args.deadline ?? String(block!.timestamp +
        BigInt(args.slices) * BigInt(args.intervalSec) + BigInt(args.graceSec ?? 86_400));
      if (!uint64Text.safeParse(deadline).success) fail(errors.invalidSpec);
      const legs = (await resolveLegs(args.legs, false)).map(({ decimals, ...leg }) => leg);
      const cancelSecret = toHex(randomBytes(32));
      const spec = {
        recipient, refundTo, inputToken: usdc, principalTotal: String(principal), feeBudgetTotal: String(budget),
        execFeePerSlice: String(execution), cancelOrRefundFee: String(cancellation), slices: args.slices,
        intervalSec: args.intervalSec, deadline, cancelHash: keccak256(cancelSecret), nonce: args.nonce ?? "0", legs,
      };
      validateSpec(spec);
      const { encoded, salt, initHash, port } = encodeOrder(spec, deployment.factory, deployment.impl);
      const announceCalldata = encodeFunctionData({ abi: registryAbi, functionName: "announce", args: [contractSpec(spec)] });
      const ticket = args.ticketFile ? await saveTicket(args.ticketFile, cancelSecret) : { cancelTicket: { cancelSecret } };
      return {
        spec, encoded, encodedBytes: (encoded.length - 2) / 2, salt, initCodeHash: initHash,
        port, exactUsdcToSend: amount(principal + budget, 6), announceCalldata,
        latchRequired: args.slices > 1 || legs.length > 1, ...ticket,
      };
    }),
    tool("dma_trace", "Read an Elysium address profile or port status.", traceInput, async args => {
      if (Boolean(args.address) === Boolean(args.spec)) fail(errors.input);
      const { rpc, deployment: available, block } = await context(true);
      const deployment = needDeployment(available);
      const at = block!.number;
      if (args.spec) {
        const snapshot = await readStatus(rpc, args.spec, deployment, at);
        return {
          ...snapshot, port: getAddress(snapshot.port), status: statuses[snapshot.status],
          state: { name: states[snapshot.state], number: snapshot.state },
          usdcBalance: amount(snapshot.usdcBalance, 6), requiredTotal: amount(snapshot.requiredTotal, 6),
          activatedAt: String(snapshot.activatedAt), lastBurstAt: String(snapshot.lastBurstAt),
          nextDueAt: String(snapshot.nextDueAt), deadline: String(snapshot.deadline),
        };
      }
      const target = args.address!;
      const [codeSize, isEip7702, delegateTarget, hype, stablecoin, dma] = decodeFunctionResult({
        abi: lensAbi, functionName: "getAddressProfile", data: await rpc.call(deployment.lens,
          encodeFunctionData({ abi: lensAbi, functionName: "getAddressProfile", args: [target] }), at),
      });
      const result = {
        address: target, classification: isEip7702 ? "7702" : codeSize === 0n ? "EOA" : "CONTRACT",
        codeSize: String(codeSize), isEip7702, delegateTarget: isEip7702 ? getAddress(delegateTarget) : null,
        hypeBalance: amount(hype, 18), usdcBalance: amount(stablecoin, 6), dmaBalance: amount(dma, 18),
      };
      if (codeSize !== 45n || keccak256(await rpc.code(target, at)) !== keccak256(cloneRuntime(deployment.impl))) {
        return result;
      }
      const [summary] = decodeFunctionResult({
        abi: lensAbi, functionName: "getPortsBatch", data: await rpc.call(deployment.lens,
          encodeFunctionData({ abi: lensAbi, functionName: "getPortsBatch", args: [[target]] }), at),
      });
      if (!summary?.isPort || getAddress(summary.port) !== target) fail(errors.code);
      return { ...result, port: {
        ...summary, port: getAddress(summary.port), recipient: getAddress(summary.recipient),
        refundTo: getAddress(summary.refundTo), status: statuses[summary.status],
        usdcBalance: amount(summary.usdcBalance, 6), lastBurstAt: String(summary.lastBurstAt),
        nextDueAt: String(summary.nextDueAt), deadline: String(summary.deadline),
      } };
    }),
    tool("dma_build_cancel_calldata", "Build an unsigned cancel call and estimate its USDC settlement.", cancelInput, async args => {
      const secret = typeof args.cancelTicket === "string" ? args.cancelTicket : args.cancelTicket.cancelSecret;
      if (keccak256(secret) !== args.spec.cancelHash) fail(errors.ticket);
      const { rpc, deployment: available, block } = await context(true);
      const deployment = needDeployment(available);
      const snapshot = await readStatus(rpc, args.spec, deployment, block!.number);
      if (snapshot.status >= 2) fail(errors.ended);
      if (args.spec.refundTo === zeroAddress || args.spec.inputToken !== usdc) fail(errors.invalidSpec);
      const maxFee = BigInt(args.spec.cancelOrRefundFee);
      const fee = snapshot.status === 1 ? maxFee : [maxFee, BigInt(args.spec.feeBudgetTotal), snapshot.usdcBalance]
        .reduce((lowest, value) => value < lowest ? value : lowest);
      if (snapshot.usdcBalance < fee) fail(errors.rpc);
      const to = snapshot.deployed ? getAddress(snapshot.port) : deployment.factory;
      const data = snapshot.deployed ? encodeFunctionData({ abi: portAbi, functionName: "cancel", args: [secret] })
        : encodeFunctionData({ abi: factoryAbi, functionName: "cancel", args: [contractSpec(args.spec), secret] });
      return { to, data, refundTo: args.spec.refundTo, keeperFee: amount(fee, 6),
        refund: amount(snapshot.usdcBalance - fee, 6), blockNumber: String(BigInt(block!.number)) };
    }),
  ];
}
