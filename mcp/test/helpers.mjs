import http from "node:http";
import { once } from "node:events";
import { mkdtemp, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { getAddress, zeroAddress } from "viem";

export const entry = fileURLToPath(new URL("../dist/server.js", import.meta.url));
export const addr = n => getAddress("0x" + n.toString(16).padStart(40, "0"));
export const token = addr(50);
export const other = addr(51);
export const deployment = { chainId: 99901, factory: addr(10), impl: addr(11), registry: addr(12), lens: addr(13) };
export const data = {
  meta: { head: { block: 100, ts: 200 } },
  hop: { fee: 3000, tsp: 60, hooks: zeroAddress },
  routes: [
    { addr: token, sym: "TOK", name: "Route token", dec: 8, pid: "0x" + "12".repeat(32),
      fee: 3000, tsp: 60, hooks: zeroAddress, n24: 50, h24: 88.5,
      q: [2, 10, 50, 200, null], gas: 90000, rk: 1 },
    { addr: other, sym: "OTH", name: "Second token", dec: 6, pid: "0x" + "13".repeat(32),
      fee: 8388608, tsp: 50, hooks: addr(20), n24: 15, h24: 7,
      q: [1, null, null, null, null], gas: 95000, rk: 2 },
  ],
};
export const compileInput = {
  recipient: addr(99), refundTo: addr(98), principalUsdc: "25", slices: 5, intervalSec: 60,
  legs: [{ token, weightBps: 10000, minOutPerSlice: "1" }],
};
export const methods = ["eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getCode"];
export function envSettings(values = {}) {
  const { DMA_DATA_FILE, DMA_DATA_URL, DMA_DEPLOYMENT, DMA_RPC_URL, DMA_RPC_FALLBACK, ...env } = process.env;
  return { ...env, DMA_RPC_FALLBACK: "", ...values };
}

export async function connect(env, binary = entry) {
  const transport = new StdioClientTransport({ command: process.execPath, args: [binary], env, stderr: "pipe" });
  let stderr = "";
  transport.stderr?.on("data", chunk => { stderr += String(chunk); });
  const client = new Client({ name: "port-client-test", version: "1.0.0" });
  await client.connect(transport);
  return { client, transport, stderr: () => stderr, close: () => client.close() };
}

export async function temporary(t, files = data, deployed = deployment) {
  const dir = await mkdtemp(join(tmpdir(), "ports-client-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const dataPath = join(dir, "routes.json");
  const configPath = join(dir, "contracts.json");
  await writeFile(dataPath, JSON.stringify(files));
  await writeFile(configPath, JSON.stringify(deployed));
  return { dir, dataPath, configPath };
}

export async function listener(handle, port = 0) {
  const server = http.createServer(async (req, res) => {
    try {
      const parts = [];
      for await (const part of req) parts.push(part);
      const body = Buffer.concat(parts).toString("utf8");
      const result = await handle(body ? JSON.parse(body) : undefined, req);
      const { status = 200, text } = result;
      res.writeHead(status, { "Content-Type": "application/json" }).end(text);
    } catch {
      res.writeHead(500).end();
    }
  });
  const first = port || Number(process.env.DMA_MCP_TEST_PORT_MIN ?? 0);
  const last = port || (first ? 18999 : 0);
  for (let candidate = first; candidate <= last; candidate++) {
    server.listen(candidate, "127.0.0.1");
    try {
      await once(server, "listening");
      break;
    } catch (error) {
      if (error.code !== "EADDRINUSE" || candidate === last) throw error;
    }
  }
  return { url: `http://localhost:${server.address().port}`, close: () => new Promise(resolve => {
    server.close(resolve);
    server.closeAllConnections();
  }) };
}

export const success = (request, result) => ({ text: JSON.stringify({ jsonrpc: "2.0", id: request.id, result }) });
export const failure = (request, code, message) => ({ text: JSON.stringify({
  jsonrpc: "2.0", id: request.id, error: { code, message },
}) });
