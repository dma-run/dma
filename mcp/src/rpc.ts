import { setTimeout as sleep } from "node:timers/promises";
import { z } from "zod";
import type { Address, Hex } from "./viem.js";
import { errors, fail, ToolError } from "./errors.js";
import { httpUrl, readHttp } from "./http.js";
import { address, chainId } from "./spec.js";

export const officialRpc = "https://rpc.elysium.kinetiq.xyz";
export const publicFallback = "https://elysium.drpc.org";
const methods = ["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getCode"] as const;
type Method = typeof methods[number];
const rpcResponse = z.object({
  jsonrpc: z.literal("2.0"), id: z.number(), result: z.unknown().optional(),
  error: z.object({ code: z.number(), message: z.string() }).optional(),
});
export const deploymentSchema = z.strictObject({
  chainId: z.literal(chainId), factory: address, impl: address, registry: address, lens: address,
});
export type Deployment = z.output<typeof deploymentSchema>;

class TransientRpcError extends Error {}
export class Reverted extends ToolError {}

function quantity(value: unknown): Hex {
  if (typeof value !== "string" || !/^0x(?:0|[1-9a-fA-F][0-9a-fA-F]{0,63})$/.test(value)) fail(errors.rpc);
  return value as Hex;
}

function rpcBytes(value: unknown): Hex {
  if (typeof value !== "string" || !/^0x(?:[a-fA-F0-9]{2})*$/.test(value)) fail(errors.rpc);
  return value as Hex;
}

export class Rpc {
  readonly #urls: URL[];
  readonly #until = Date.now() + 24_000;
  readonly #verified = new Set<string>();
  #nextId = 0;

  constructor(primary: string, fallback: string) {
    try {
      this.#urls = [...new Set([primary, fallback].filter(Boolean))].map(httpUrl);
      if (this.#urls.length === 0) fail(errors.rpc);
    } catch {
      fail(errors.rpc);
    }
  }

  async #single(url: URL, method: Method, params: unknown[]) {
    const timeout = Math.min(3_500, this.#until - Date.now());
    if (timeout <= 0) fail(errors.rpc);
    const id = ++this.#nextId;
    let response: Awaited<ReturnType<typeof readHttp>>;
    try {
      response = await readHttp(url, timeout, 2 * 1024 * 1024, JSON.stringify({ jsonrpc: "2.0", id, method, params }));
    } catch {
      throw new TransientRpcError();
    }
    if (response.status === 429 || response.status >= 500) throw new TransientRpcError();
    if (response.status !== 200) fail(errors.rpc);
    if (!response.text.trim()) fail(errors.unknown);
    let parsed: unknown;
    try {
      parsed = JSON.parse(response.text);
    } catch {
      fail(errors.rpc);
    }
    if (parsed === null) fail(errors.unknown);
    const result = rpcResponse.safeParse(parsed);
    if (!result.success || result.data.id !== id) fail(errors.rpc);
    const { error, result: value } = result.data;
    if (error) {
      if ([-32017, -32005, 429].includes(error.code)) throw new TransientRpcError();
      if (method === "eth_call" && (error.code === 3 ||
        (error.code === -32000 && /^execution reverted(\b|:)/i.test(error.message)))) {
        throw new Reverted(errors.rpc);
      }
      fail(errors.rpc);
    }
    if (value === null || value === undefined || value === "") fail(errors.unknown);
    return value;
  }

  async #request(method: Method, params: unknown[] = []) {
    if (!methods.includes(method)) fail(errors.rpc);
    for (const url of this.#urls) {
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          if (!this.#verified.has(url.href)) {
            const id = BigInt(quantity(await this.#single(url, "eth_chainId", [])));
            if (id !== BigInt(chainId)) fail(errors.chain);
            this.#verified.add(url.href);
          }
          if (method === "eth_chainId") return chainId;
          return await this.#single(url, method, params);
        } catch (error) {
          if (!(error instanceof TransientRpcError)) throw error;
          if (attempt < 2) await sleep(100 * (2 ** attempt));
        }
      }
    }
    fail(errors.rpc);
  }

  verifyChain() {
    return this.#request("eth_chainId");
  }

  async head() {
    const block = z.object({ number: z.string(), timestamp: z.string() })
      .safeParse(await this.#request("eth_getBlockByNumber", ["latest", false]));
    if (!block.success) fail(errors.rpc);
    return { number: quantity(block.data.number), timestamp: BigInt(quantity(block.data.timestamp)) };
  }

  async code(target: Address, at: Hex | "latest" = "latest") {
    return rpcBytes(await this.#request("eth_getCode", [target, at]));
  }

  async call(to: Address, data: Hex, at: Hex) {
    return rpcBytes(await this.#request("eth_call", [{ to, data }, at]));
  }

  async checkCode(deployment: Deployment, at: Hex | "latest" = "latest") {
    const contracts = [deployment.factory, deployment.impl, deployment.registry, deployment.lens];
    for (const contract of contracts) {
      if (await this.code(contract, at) === "0x") fail(errors.code);
    }
  }
}
