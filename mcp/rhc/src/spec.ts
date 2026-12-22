import { z } from "zod";
import { concatHex, decodeAbiParameters, encodeAbiParameters, getAddress, getCreate2Address, keccak256,
  parseAbiParameters, stringToHex, zeroAddress, zeroHash, type Address, type Hex } from "./viem.js";

export const chainId = 4663;
export const usdg = "0x5fc5360d0400a0fd4f2af552add042d716f1d168";
export const specType = "(uint8,uint64,address,address,address,uint128,uint128,uint128,uint128,uint128,uint8," +
  "uint16,uint32,uint64,bytes32,uint64,(address,uint16,uint256,uint24,int24,address,uint24,int24,address)[])";

export class ToolError extends Error {}
export function check(value: unknown, code = "invalid_input"): asserts value {
  if (!value) throw new ToolError(code);
}

// JSON.parse alone silently rounds long fractions and discards duplicate keys.
// Money and price decimals travel in strings. Numeric literals are unsigned safe integers.
export function checkJson(text: string) {
  const stack: Set<string>[] = [];
  for (const match of text.matchAll(/"(?:\\.|[^"\\])*"(?:\s*:)?|[{}]|-?[0-9][0-9eE+.\-]*/gu)) {
    const token = match[0];
    if (token === "{") stack.push(new Set());
    else if (token === "}") stack.pop();
    else if (token[0] !== '"') {
      check(/^\d+$/.test(token) && Number.isSafeInteger(Number(token)), "invalid_integer");
    } else if (token.endsWith(":")) {
      const key = JSON.parse(token.slice(0, -1)) as string;
      const object = stack.at(-1);
      check(object && !object.has(key), "duplicate_field");
      object.add(key);
    }
  }
}

export function hex(value: unknown, bytes?: number): Hex {
  check(typeof value === "string" && /^0x([a-fA-F0-9]{2})*$/.test(value) &&
    (bytes === undefined || value.length === 2 + bytes * 2), "invalid_hex");
  return value.toLowerCase() as Hex;
}

export function address(value: unknown, allowZero = false): Address {
  const lower = hex(value, 20);
  check((allowZero || lower !== zeroAddress) &&
    (value === lower || value === "0x" + lower.slice(2).toUpperCase() || value === getAddress(lower)),
    "invalid_address");
  return lower;
}

export function uint(x: unknown, bits: number): bigint {
  check(typeof x === "bigint" || typeof x === "number" && Number.isSafeInteger(x) ||
    typeof x === "string" && /^\d{1,78}$/.test(x), "invalid_integer");
  const n = BigInt(x);
  check(n >= 0n && n < 1n << BigInt(bits), "out_of_range");
  return n;
}

const small = (bits: number) => z.unknown().transform(x => Number(uint(x, bits)));
const wide = (bits: number) => z.unknown().transform(x => uint(x, bits).toString());
const addr = z.string().transform(x => address(x));
const hook = z.string().transform(x => address(x, true));

const legFields = {
  token: addr, weightBps: small(16), maxPriceX36: wide(256),
  fee1: small(24), tickSpacing1: small(23), hooks1: hook,
  fee2: small(24), tickSpacing2: small(23), hooks2: hook,
};
const fields = {
  version: small(8), chainId: small(64), recipient: addr, refundTo: addr, inputToken: addr,
  minDepositTotal: wide(128), maxDepositTotal: wide(128), feeBudgetTotal: wide(128),
  execFeePerSlice: wide(128), cancelOrRefundFee: wide(128), slices: small(8),
  stepDownBps: small(16), intervalSec: small(32), deadline: wide(64),
  cancelHash: z.string().transform(x => hex(x, 32)), nonce: wide(64),
};
const schema = z.strictObject({ ...fields, legs: z.array(z.strictObject(legFields)).min(1).max(10) });
export type Spec = z.output<typeof schema>;
export type Leg = Spec["legs"][number];

export function budget(n: number, execution: bigint, close: bigint) {
  return BigInt(n - 1) * execution + (execution > close ? execution : close);
}

export function minimumDeposit(maximum: bigint, fees: bigint, slices: number, weights: number[], bps = 100) {
  check(uint(maximum, 128) > uint(fees, 128) && 1 <= slices && slices <= 24 && Number.isInteger(slices) &&
    Number.isInteger(bps) && bps >= 0 && bps <= 10000 && weights.length > 0 && weights.length <= 10 &&
    weights.every(w => Number.isInteger(w) && w > 0) && weights.reduce((s, w) => s + w, 0) === 10000, "invalid_range");
  const floor = weights.slice(0, -1).reduce((n, w) => {
    const required = 1n + 9999n / BigInt(w);
    return n > required ? n : required;
  }, BigInt(weights.length));
  const lower = fees + BigInt(slices) * floor;
  check(lower <= maximum, "deposit_too_small");
  const tolerated = (maximum * BigInt(10000 - bps) + 9999n) / 10000n;
  return lower > tolerated ? lower : tolerated;
}

function fraction(amount: string, precision: number) {
  check(typeof amount === "string" && amount.length <= 160 && /^(0|[1-9]\d*)(\.\d+)?$/.test(amount),
    "invalid_decimal");
  const [whole, part = ""] = amount.split(".");
  check(part.length <= precision, "excess_precision");
  return [BigInt(whole + part), 10n ** BigInt(part.length)] as const;
}

export function deposit(amount: string) {
  const [p, q] = fraction(amount, 6);
  return uint(p * 1000000n / q, 128);
}

export function priceX36(amount: string, decimals: number) {
  const [p, q] = fraction(amount, 78);
  const price = uint(p * 10n ** 42n / (q * 10n ** uint(decimals, 8)), 256);
  check(price > 0n, "zero_price_cap");
  return price;
}

export function validateSchedule(n: number, step: number, interval: number) {
  check(n >= 1 && n <= 24 && (n === 1 ? step === 0 :
    step <= 2000 && (n - 1) * step < 10000 && (interval >= 60 || step >= 50)), "invalid_schedule");
}

export function normalize(value: unknown): Spec {
  const input = value as Record<string, unknown> | null;
  check((input?.version === 2 || input?.version === "2") &&
    (input.chainId === chainId || input.chainId === "4663" || input.chainId === 4663n), "wrong_chain_or_version");
  const s = schema.parse(value);
  check(s.inputToken === usdg && s.cancelHash !== zeroHash, "invalid_spec");
  validateSchedule(s.slices, s.stepDownBps, s.intervalSec);
  const max = BigInt(s.maxDepositTotal), min = BigInt(s.minDepositTotal), fees = BigInt(s.feeBudgetTotal);
  check(fees >= budget(s.slices, BigInt(s.execFeePerSlice), BigInt(s.cancelOrRefundFee)), "budget_too_small");
  check(min <= max && min >= minimumDeposit(max, fees, s.slices, s.legs.map(l => l.weightBps), 10000),
    "invalid_range");
  const tokens = new Set<Address>();
  for (const l of s.legs) {
    check(!tokens.has(l.token), "duplicate_token");
    tokens.add(l.token);
    check(l.token !== usdg && l.tickSpacing2 > 0 &&
      (l.tickSpacing1 > 0 || l.fee1 === 0 && l.hooks1 === zeroAddress), "invalid_path");
    check(BigInt(l.maxPriceX36) * BigInt(10000 - (s.slices - 1) * s.stepDownBps) >= 10000n, "zero_price_cap");
  }
  return s;
}

export function allocate(amount: bigint, weights: number[]) {
  let left = amount;
  return weights.map((w, j) => {
    const raw = j === weights.length - 1 ? left : amount * BigInt(w) / 10000n;
    check(raw > 0n, "deposit_too_small");
    left -= raw;
    return raw;
  });
}

export function slice(s: Spec, principal: bigint, done: number) {
  check(Number.isInteger(done) && done >= 0 && done < s.slices, "invalid_slice");
  const base = principal / BigInt(s.slices);
  const amount = done + 1 === s.slices ? principal - BigInt(done) * base : base;
  const inputs = allocate(amount, s.legs.map(l => l.weightBps));
  const caps = s.legs.map(l => BigInt(l.maxPriceX36) * BigInt(10000 - done * s.stepDownBps) / 10000n);
  const required = caps.map((p, i) => (inputs[i] * 10n ** 36n + p - 1n) / p);
  return { sliceInput: String(amount), legInputs: inputs.map(String), caps: caps.map(String),
    nextRequiredOuts: required.map(String) };
}

export function abi(types: string, values: readonly unknown[]): Hex {
  return encodeAbiParameters(parseAbiParameters(types), values);
}

export function decode(types: string, raw: Hex): readonly unknown[] {
  const values = decodeAbiParameters(parseAbiParameters(types), raw);
  check(abi(types, values) === raw.toLowerCase(), "invalid_abi");
  return values;
}

export function calldata(name: string, types = "", values: readonly unknown[] = []): Hex {
  const selector = keccak256(stringToHex(name + "(" + types + ")")).slice(0, 10) as Hex;
  return types ? concatHex([selector, abi(types, values)]) : selector;
}

export function tuple(s: Spec) {
  return [
    s.version, BigInt(s.chainId), s.recipient, s.refundTo, s.inputToken, BigInt(s.minDepositTotal),
    BigInt(s.maxDepositTotal), BigInt(s.feeBudgetTotal), BigInt(s.execFeePerSlice), BigInt(s.cancelOrRefundFee),
    s.slices, s.stepDownBps, s.intervalSec, BigInt(s.deadline), s.cancelHash, BigInt(s.nonce),
    s.legs.map(l => [l.token, l.weightBps, BigInt(l.maxPriceX36), l.fee1, l.tickSpacing1, l.hooks1,
      l.fee2, l.tickSpacing2, l.hooks2]),
  ];
}

export function unpack(raw: Hex) {
  const values = decode(specType, raw)[0] as unknown[];
  const record = (keys: string[], data: unknown[]) => Object.fromEntries(keys.map((k, i) => [k, data[i]]));
  const legs = (values[16] as unknown[][]).map(l => record(Object.keys(legFields), l));
  return normalize({ ...record(Object.keys(fields), values), legs });
}

export function cloneRuntime(impl: Address) {
  return concatHex(["0x363d3d373d3d3d363d73", address(impl), "0x5af43d82803e903d91602b57fd5bf3"]);
}

export function portOf(factory: Address, impl: Address, value: unknown) {
  const encoded = abi(specType, [tuple(normalize(value))]);
  const salt = keccak256(encoded);
  const initHash = keccak256(concatHex(["0x3d602d80600a3d3981f3", cloneRuntime(impl)]));
  const port = address(getCreate2Address({ from: address(factory), salt, bytecodeHash: initHash }));
  return { encoded, salt, initHash, port };
}
