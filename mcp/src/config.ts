import { readFile } from "node:fs/promises";
import { z } from "zod";
import { errors, fail } from "./errors.js";
import { deploymentSchema, officialRpc, publicFallback, Rpc, type Deployment } from "./rpc.js";

const packageUrl = new URL("../package.json", import.meta.url);
const settingsUrl = new URL("./settings.json", import.meta.url);
const manifestSchema = z.object({
  name: z.string().min(1), version: z.string(),
  private: z.boolean(), bin: z.record(z.string(), z.string()),
});

export async function configuration() {
  const manifest = manifestSchema.parse(JSON.parse(await readFile(packageUrl, "utf8")));
  const configured: { deployment: unknown; dataUrl: string | null } = JSON.parse(await readFile(settingsUrl, "utf8"));
  return {
    ...manifest,
    dataFile: process.env.DMA_DATA_FILE,
    dataUrl: process.env.DMA_DATA_URL ?? configured.dataUrl,
    async deployment(): Promise<Deployment | undefined> {
      let value = configured.deployment;
      if (process.env.DMA_DEPLOYMENT) {
        try {
          value = JSON.parse(await readFile(process.env.DMA_DEPLOYMENT, "utf8"));
          if (value === null) fail(errors.deploymentInvalid);
        } catch {
          fail(errors.deploymentInvalid);
        }
      }
      if (value === null) return undefined;
      const parsed = deploymentSchema.safeParse(value);
      if (!parsed.success) fail(errors.deploymentInvalid);
      return parsed.data;
    },
    rpc() {
      return new Rpc(process.env.DMA_RPC_URL ?? officialRpc, process.env.DMA_RPC_FALLBACK ?? publicFallback);
    },
  };
}

export type Config = Awaited<ReturnType<typeof configuration>>;
