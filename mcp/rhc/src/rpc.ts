import { createHash } from "node:crypto";
import { readFile, stat } from "node:fs/promises";
import http from "node:http";
import https from "node:https";
import { setTimeout as pause } from "node:timers/promises";
import { z } from "zod";
import { address, calldata, chainId, check, checkJson, decode, hex, portOf, specType, ToolError, tuple, uint,
  usdg, type Spec } from "./spec.js";
import { keccak256, zeroAddress, type Address, type Hex } from "./viem.js";

const official = "https://rpc.mainnet.chain.robinhood.com";
const manager = "0x8366a39cc670b4001a1121b8f6a443a643e40951";
const stateView = "0xf3334192d15450cdd385c8b70e03f9a6bd9e673b";
export const quoter = "0x8dc178efb8111bb0973dd9d722ebeff267c98f94";
export const multicall = "0xca11bde05977b3631167028862be2a173976ca11";
const external = {
  [usdg]: "0x864cc9ad53b338b82da1f7cab85ab0b3d5c8861acb422b6fec63cf36234f36a6",
  [manager]: "0xbd3881180b547f5fe817545743cfb4343e96b1bc6640dcd70c106b0066e95626",
  [stateView]: "0x7d9c591e0956fd89d98feb4ffcfe8bf1f7a62bd485edd979fa21d104b49878a6",
  [quoter]: "0xd707b1da8cb165e5ea35a3b4450d971eb562ec171e23492aa117036b78a868f6",
  [multicall]: "0xd5c15df687b16f2ff992fc8d767b4216323184a2bbc6ee2f9c398c318e770891",
};
const names = ["factory", "portImpl", "registry", "lens", "executor"] as const;
const addr = z.string().transform(x => address(x));
const hash = z.string().transform(x => hex(x, 32));
const height = z.number().int().positive();
const deploymentSchema = z.strictObject({
  version: z.literal(2), chainId: z.literal(chainId), usdg: z.literal(usdg), poolManager: z.literal(manager),
  stateView: z.literal(stateView), quoter: z.literal(quoter), multicall: z.literal(multicall),
  factory: addr, portImpl: addr, registry: addr, lens: addr, executor: addr, executorOwner: addr,
  deployer: addr, startBlock: height, startHash: hash, factoryTx: hash,
  runtimeKeccak: z.record(z.enum(names), hash), deploymentId: hash,
  fork: z.strictObject({ block: height, hash }).nullable(), latchThreshold: z.string().regex(/^[1-9]\d*$/),
});
export type Deployment = z.output<typeof deploymentSchema>;
export type Head = { block: number, hash: Hex, timestamp: number };
export type Context = { rpc: Rpc, d: Deployment, head: Head, token: Address, marketFile?: string };

function canonical(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  check(!Array.isArray(value), "invalid_deployment");
  const map = value as Record<string, unknown>;
  return "{" + Object.keys(map).sort().map(k => JSON.stringify(k) + ":" + canonical(map[k])).join(",") + "}";
}

export async function readJson(path: string | undefined, limit: number): Promise<unknown> {
  check(path, "missing_configuration");
  const info = await stat(path);
  check(info.isFile() && info.size <= limit, "invalid_file");
  const data = await readFile(path);
  check(data.length <= limit, "invalid_file");
  const text = data.toString("utf8");
  const value = JSON.parse(text);
  checkJson(text);
  return value;
}

export async function deployment(path?: string) {
  const input = await readJson(path, 32768);
  const c = input as Partial<Deployment> | null;
  check(c?.chainId === chainId && c.version === 2, "wrong_chain_or_version");
  const d = deploymentSchema.parse(input);
  const { deploymentId, ...body } = d;
  check(deploymentId === "0x" + createHash("sha256").update(canonical(body)).digest("hex"), "wrong_deployment");
  const all = [...names.map(n => d[n]), d.executorOwner, d.deployer];
  check(all.every(a => !(a in external)) && new Set(all).size === all.length &&
    uint(d.latchThreshold, 256) && (!d.fork || d.startBlock > d.fork.block), "invalid_deployment");
  return d;
}

export function quantity(value: unknown) {
  check(typeof value === "string" && /^0x(0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/.test(value), "invalid_rpc");
  const number = Number(BigInt(value));
  check(Number.isSafeInteger(number), "invalid_rpc");
  return number;
}

export function tag(n: number) {
  check(Number.isSafeInteger(n) && n >= 0);
  return "0x" + n.toString(16);
}

type Method = "eth_chainId" | "eth_getCode" | "eth_getBlockByNumber" | "eth_getTransactionReceipt" |
  "eth_getLogs" | "eth_call";

export class Rpc {
  private id = 0;
  private url: string;
  readonly local: boolean;

  constructor(url = official) {
    this.local = /^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/.test(url) && Number(url.split(":")[2]) <= 65535;
    check(url === official || this.local, "invalid_rpc_url");
    this.url = url;
  }

  private send(body: string): Promise<unknown> {
    return new Promise((resolve, reject) => {
      const fail = (code = "rpc_unavailable") => reject(new ToolError(code));
      const request = (this.local ? http : https).request(this.url, {
        method: "POST", family: 4, signal: AbortSignal.timeout(20000),
        headers: { "User-Agent": "dma-mcp/0.2.0", "Content-Type": "application/json" },
      }, response => {
        const parts: Buffer[] = [];
        let size = 0;
        response.on("error", () => fail());
        response.on("data", (chunk: Buffer) => {
          size += chunk.length;
          if (size > 8 * 1024 * 1024) {
            fail("response_too_large");
            response.destroy();
          } else parts.push(chunk);
        });
        response.on("end", () => {
          const status = response.statusCode ?? 0;
          if (status === 429 || status >= 500) return fail();
          if (status !== 200) return fail("invalid_rpc");
          const text = Buffer.concat(parts).toString("utf8").trim();
          if (!text || text === "null") return fail();
          try { resolve(JSON.parse(text)); } catch { fail("invalid_rpc"); }
        });
      });
      request.on("error", () => fail());
      request.end(body);
    });
  }

  async read(method: Method, ...params: unknown[]) {
    const id = ++this.id;
    const body = JSON.stringify({ jsonrpc: "2.0", id, method, params });
    for (let i = 0; ; ++i) {
      try {
        const reply = await this.send(body) as { jsonrpc?: string, id?: number, result?: unknown,
          error?: { code: number, message?: string } };
        check(reply.jsonrpc === "2.0" && reply.id === id, "invalid_rpc");
        if (reply.error) {
          const { code, message = "" } = reply.error;
          if (code === 3 || /execution reverted/i.test(message)) throw new ToolError("reverted");
          if (method === "eth_call" && /out of gas|gas required exceeds|gas cap/i.test(message))
            throw new ToolError("call_limit");
          if (code === -32005 || code === -32017 ||
            /rate limit|timeout|temporarily|missing trie|historical state|state is not available/i.test(message))
            throw new ToolError("rpc_unavailable");
          throw new ToolError("rpc_error");
        }
        check(reply.result !== undefined && reply.result !== null, "rpc_unavailable");
        return reply.result;
      } catch (error) {
        if (i >= 3 || !(error instanceof ToolError) || error.message !== "rpc_unavailable") throw error;
        await pause(500 * 2 ** i);
      }
    }
  }

  async header(n?: number): Promise<Head> {
    const h = await this.read("eth_getBlockByNumber", n === undefined ? "latest" : tag(n), false) as
      Record<string, unknown>;
    const block = quantity(h.number);
    check(n === undefined || n === block, "wrong_block");
    return { block, hash: hex(h.hash, 32), timestamp: quantity(h.timestamp) };
  }

  async canonical(h: Pick<Head, "block" | "hash"> & Partial<Head>) {
    const here = await this.header(h.block);
    check(here.hash === h.hash && (h.timestamp === undefined || here.timestamp === h.timestamp), "reorg");
  }

  async call(to: Address, data: Hex, head: Head) {
    return hex(await this.read("eth_call", { to, data }, tag(head.block)));
  }

  async code(to: Address, h: Head) {
    return hex(await this.read("eth_getCode", to, tag(h.block)));
  }

  async verify(d: Deployment, marketFile?: string): Promise<Context> {
    check(quantity(await this.read("eth_chainId")) === chainId, "wrong_chain_or_version");
    if (d.fork) {
      check(this.local, "wrong_deployment");
      await this.canonical(d.fork);
    }
    const head = await this.header();
    check(head.block >= d.startBlock, "wrong_deployment");
    await this.canonical({ block: d.startBlock, hash: d.startHash });
    const receipt = await this.read("eth_getTransactionReceipt", d.factoryTx) as Record<string, unknown>;
    check(receipt.transactionHash === d.factoryTx && receipt.blockHash === d.startHash &&
      quantity(receipt.blockNumber) === d.startBlock && quantity(receipt.status) === 1 &&
      address(receipt.contractAddress) === d.factory && address(receipt.from) === d.deployer, "wrong_start");
    const contracts = [...Object.entries(external), ...names.map(k => [d[k], d.runtimeKeccak[k]])];
    for (const [target, digest] of contracts) {
      const code = await this.code(address(target), head);
      check(code !== "0x" && keccak256(code) === digest, "wrong_code");
    }
    const links: [Address, string, Address][] = [
      [d.factory, "portImpl", d.portImpl], [d.factory, "usdg", usdg], [d.factory, "poolManager", manager],
      [d.portImpl, "factory", d.factory], [d.portImpl, "poolManager", manager], [d.portImpl, "usdg", usdg],
      [d.registry, "portFactory", d.factory], [d.executor, "factory", d.factory], [d.executor, "owner", d.executorOwner],
      [d.lens, "factory", d.factory], [quoter, "poolManager", manager], [stateView, "poolManager", manager],
    ];
    const calls = [...links.map(([to, fn]) => [to, true, calldata(fn)]),
      [usdg, true, calldata("decimals")], [d.lens, true, calldata("getFactoryState")]];
    const data = await this.call(multicall, calldata("aggregate3", "(address,bool,bytes)[]", [calls]), head);
    const results = decode("(bool,bytes)[]", data)[0] as [boolean, Hex][];
    check(results.length === calls.length && results.every(([ok, raw]) => ok && raw !== "0x"), "wrong_link");
    links.forEach(([, , target], i) => {
      check(address(decode("address", results[i][1])[0]) === target, "wrong_link");
    });
    check(decode("uint8", results[links.length][1])[0] === 6, "wrong_decimals");
    const factory = decode("address,address,uint256,address,address,address", results[links.length + 1][1]);
    const token = address(factory[0], true), setter = address(factory[1], true);
    check(address(factory[3]) === d.portImpl && address(factory[4]) === usdg && address(factory[5]) === manager &&
      String(factory[2]) === d.latchThreshold && (token === zeroAddress ? setter === d.deployer :
        token !== usdg && setter === zeroAddress), "wrong_factory");
    await this.canonical(head);
    return { rpc: this, d, head, token, marketFile };
  }
}

export async function predict({ d, rpc, head }: Context, s: Spec) {
  const local = portOf(d.factory, d.portImpl, s);
  const raw = await rpc.call(d.factory, calldata("predictPort", specType, [tuple(s)]), head);
  const [port, salt] = decode("address,bytes32", raw);
  check(address(port) === local.port && salt === local.salt, "port_mismatch");
  return local;
}
