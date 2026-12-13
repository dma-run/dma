import {
  concatHex, encodeAbiParameters, formatUnits, getAddress, getCreate2Address, keccak256,
  zeroAddress, zeroHash, type Address, type Hex,
} from "./viem.js";
import { z } from "zod";
import { abi as registryAbi } from "./contracts/PortRegistry.js";
import { errors, fail } from "./errors.js";

export const chainId = 99901;
export const usdc: Address = "0xb47c4C8F73F009CC0C0d3f92B388d13E293F0B65";
export const quoter = "0x379F556c5a748BD7Cc9baF0F7A344094Ac1814f5";
export const uint128Max = (1n << 128n) - 1n;
export const bps = 10_000n;

export const address = z.string().regex(/^0x[0-9a-fA-F]{40}$/).transform(x => getAddress(x.toLowerCase()));
export const bytes32 = z.string().regex(/^0x[0-9a-fA-F]{64}$/).transform(x => x.toLowerCase() as Hex);
const uint = (max: number) => z.number().int().min(0).max(max);
const integerText = (bits: number) => z.string().regex(/^(0|[1-9][0-9]*)$/)
  .refine(text => text.length <= Math.ceil(bits * Math.log10(2)) && BigInt(text) < (1n << BigInt(bits)));
export const uint64Text = integerText(64);
export const uint128Text = integerText(128);
export const uint16 = uint(65_535);
export const uint32 = uint(4_294_967_295);
export const uint24 = uint(16_777_215);
export const int24 = z.number().int().min(-8_388_608).max(8_388_607);
export const uint8 = uint(255);
export const legSchema = z.strictObject({
  token: address, weightBps: uint16, minOutPerSlice: uint128Text,
  fee1: uint24, tick1: int24, hooks1: address, fee2: uint24, tick2: int24, hooks2: address,
});
export const specSchema = z.strictObject({
  recipient: address, refundTo: address, inputToken: address,
  principalTotal: uint128Text, feeBudgetTotal: uint128Text, execFeePerSlice: uint128Text,
  cancelOrRefundFee: uint128Text, slices: uint8, intervalSec: uint32, deadline: uint64Text,
  cancelHash: bytes32, nonce: uint64Text, legs: z.array(legSchema).max(10),
});
export type Spec = z.output<typeof specSchema>;

export function contractSpec(spec: Spec) {
  return {
    ...spec,
    principalTotal: BigInt(spec.principalTotal),
    feeBudgetTotal: BigInt(spec.feeBudgetTotal),
    execFeePerSlice: BigInt(spec.execFeePerSlice),
    cancelOrRefundFee: BigInt(spec.cancelOrRefundFee),
    deadline: BigInt(spec.deadline),
    nonce: BigInt(spec.nonce),
    legs: spec.legs.map(({ minOutPerSlice, tick1, tick2, ...leg }) => ({
      ...leg, minOutPerSlice: BigInt(minOutPerSlice), tickSpacing1: tick1, tickSpacing2: tick2,
    })),
  };
}

export function minimumBudget(slices: number, execution: bigint, cancellation: bigint) {
  const full = BigInt(slices) * execution;
  const stopped = BigInt(slices - 1) * execution + cancellation;
  return full > stopped ? full : stopped;
}

export function compileBudget(slices: number, execution: bigint, cancellation: bigint) {
  if (slices < 1 || slices > 24) fail(errors.invalidSpec);
  const budget = minimumBudget(slices, execution, cancellation);
  if (budget > uint128Max) fail(errors.budget);
  return budget;
}

export function legAmounts(base: bigint, weights: readonly number[]) {
  let remaining = base;
  return weights.map((weight, i) => {
    if (i === weights.length - 1) return remaining;
    const raw = base * BigInt(weight) / bps;
    remaining -= raw;
    return raw;
  });
}

export function validateSpec(spec: Spec) {
  if (spec.recipient === zeroAddress || spec.refundTo === zeroAddress ||
      spec.inputToken !== usdc || spec.cancelHash === zeroHash) fail(errors.invalidSpec);
  const { slices, legs } = spec;
  if (slices < 1 || slices > 24 || legs.length < 1 || legs.length > 10 ||
      (slices > 1 && spec.intervalSec < 60)) fail(errors.invalidSpec);
  const base = BigInt(spec.principalTotal) / BigInt(slices);
  if (base === 0n) fail(errors.invalidSpec);
  if (BigInt(spec.feeBudgetTotal) < minimumBudget(slices, BigInt(spec.execFeePerSlice),
    BigInt(spec.cancelOrRefundFee))) fail(errors.budget);

  let total = 0;
  for (const leg of legs) {
    if (BigInt(leg.minOutPerSlice) === 0n) fail(errors.zeroMin);
    if (leg.token === zeroAddress || leg.token === usdc || leg.weightBps === 0 ||
        leg.tick1 <= 0 || leg.tick2 <= 0) fail(errors.invalidSpec);
    total += leg.weightBps;
  }
  if (new Set(legs.map(leg => leg.token)).size !== legs.length) fail(errors.duplicate);
  if (total !== Number(bps) || legAmounts(base, legs.map(leg => leg.weightBps)).some(n => n === 0n)) {
    fail(errors.invalidSpec);
  }
}

export function cloneRuntime(impl: Address) {
  return concatHex(["0x363d3d373d3d3d363d73", impl.toLowerCase() as Address, "0x5af43d82803e903d91602b57fd5bf3"]);
}

export function encodeOrder(spec: Spec, factory: Address, impl: Address) {
  const encoded = encodeAbiParameters(registryAbi.find(entry => entry.name === "announce")!.inputs,
    [contractSpec(spec)]);
  const salt = keccak256(encoded);
  const initHash = keccak256(concatHex(["0x3d602d80600a3d3981f3", cloneRuntime(impl)]));
  const port = getCreate2Address({ from: factory, salt, bytecodeHash: initHash });
  return { encoded, salt, initHash, port };
}

export const decimalInput = z.union([z.string().regex(/^\d{1,40}(\.\d{1,80})?$/), z.number().nonnegative()]);

export function decimalRaw(value: string | number, decimals: number, truncate = false) {
  const match = /^(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/i.exec(String(value));
  if (!match) fail(errors.input);
  const [, whole, fraction = "", exponent = "0"] = match;
  const shift = decimals + Number(exponent) - fraction.length;
  const coefficient = BigInt(whole + fraction);
  if (Math.abs(shift) > 400) fail(errors.input);
  if (shift >= 0) return coefficient * (10n ** BigInt(shift));
  const scale = 10n ** BigInt(-shift);
  if (!truncate && coefficient % scale !== 0n) fail(errors.input);
  return coefficient / scale;
}

export function amount(raw: bigint, decimals: number) {
  return { raw: String(raw), formatted: formatUnits(raw, decimals) };
}
