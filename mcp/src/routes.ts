import { readFile } from "node:fs/promises";
import { z } from "zod";
import { zeroAddress } from "./viem.js";
import type { Config } from "./config.js";
import { errors, fail } from "./errors.js";
import { httpUrl, readHttp } from "./http.js";
import { address, amount, bytes32, decimalRaw, int24, uint8, uint24 } from "./spec.js";

const routeSchema = z.object({
  addr: address, sym: z.string(), name: z.string(), dec: uint8, pid: bytes32,
  fee: uint24, tsp: int24, hooks: address,
  n24: z.number().int().nonnegative(), h24: z.number().nonnegative(),
  q: z.array(z.union([z.number().nonnegative(), z.string().regex(/^\d+(\.\d+)?$/)]).nullable()).length(5),
  gas: z.number().nonnegative().nullable(), rk: z.number().int().nonnegative(),
});
const fileSchema = z.object({
  meta: z.object({ head: z.object({ block: z.number().int(), ts: z.number().int(), gwei: z.number().optional() }),
    asOf: z.union([z.string(), z.number()]).optional() }),
  asOf: z.union([z.string(), z.number()]).optional(),
  hop: z.object({ fee: z.literal(3000), tsp: z.literal(60), hooks: address })
    .refine(hop => hop.hooks === zeroAddress),
  routes: z.array(routeSchema),
});
export type SiteData = z.output<typeof fileSchema>;

export class Routes {
  #cached?: { until: number; data: SiteData };
  #loading?: Promise<SiteData>;

  constructor(private readonly config: Config) {}

  async #load() {
    const { dataFile, dataUrl } = this.config;
    if (!dataFile && !dataUrl) fail(errors.source);
    try {
      let text: string;
      if (dataFile) {
        text = await readFile(dataFile, "utf8");
      } else {
        const response = await readHttp(httpUrl(dataUrl!), 4_000, 32 * 1024 * 1024);
        if (response.status !== 200) fail(errors.routeData);
        text = response.text;
      }
      const data = fileSchema.parse(JSON.parse(text));
      this.#cached = { data, until: Date.now() + 300_000 };
      return data;
    } catch {
      fail(errors.routeData);
    }
  }

  get() {
    if (this.#cached && this.#cached.until > Date.now()) return Promise.resolve(this.#cached.data);
    this.#loading ??= this.#load().finally(() => { this.#loading = undefined; });
    return this.#loading;
  }

  async list(input: { query?: string; hooks?: "any" | "none" | "only"; minN24?: number; limit?: number }) {
    const data = await this.get();
    const query = input.query?.trim().toLowerCase();
    const routes = data.routes.filter(row =>
      row.n24 >= (input.minN24 ?? 0) &&
      (input.hooks !== "none" || row.hooks === zeroAddress) &&
      (input.hooks !== "only" || row.hooks !== zeroAddress) &&
      (!query || [row.addr, row.sym, row.name].some(value => value.toLowerCase().includes(query))));
    return {
      routes: routes.slice(0, input.limit ?? 20).map(row => ({
        ...row,
        h24: amount(decimalRaw(row.h24, 18, true), 18),
        q: row.q.map(quote => quote === null || Number(quote) === 0 ? null : amount(decimalRaw(quote, row.dec, true), row.dec)),
      })),
      head: data.meta.head,
      asOf: data.asOf ?? data.meta.asOf ?? new Date(data.meta.head.ts * 1000).toISOString(),
    };
  }
}
