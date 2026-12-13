#!/usr/bin/env node
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { CallToolRequestSchema, ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { decodeFunctionResult, encodeFunctionData, getAddress, keccak256 } from "./viem.js";
import { configuration, type Config } from "./config.js";
import { abi as factoryAbi } from "./contracts/PortFactory.js";
import { abi as registryAbi } from "./contracts/PortRegistry.js";
import { abi as lensAbi } from "./contracts/PortLens.js";
import { errors, ToolError } from "./errors.js";
import { Routes } from "./routes.js";
import { cloneRuntime, usdc } from "./spec.js";

const envNames = ["DMA_DEPLOYMENT", "DMA_DATA_URL", "DMA_DATA_FILE", "DMA_RPC_URL", "DMA_RPC_FALLBACK"];
const generalError = "Request could not be completed.";

function help(config: Config) {
  console.log([
    Object.keys(config.bin)[0] + " [--help | doctor | init]",
    "Run without arguments for MCP over stdio.",
    "doctor   Check chain, contracts, and route data",
    "init     Print MCP client configuration",
    "Environment  " + envNames.join(", "),
  ].join("\n"));
}

function init(config: Config) {
  const name = Object.keys(config.bin)[0];
  const command = config.private ? process.execPath : "npx";
  const args = config.private ? [process.argv[1]] : ["-y", config.name + "@" + config.version];
  const json = JSON.stringify({ mcpServers: { [name]: { command, args } } }, null, 2);
  for (const client of ["Claude Code (.mcp.json)", "Claude Desktop (claude_desktop_config.json)", "Cursor (.cursor/mcp.json)"]) {
    console.log(client + "\n" + json + "\n");
  }
  console.log(`Codex (config.toml)\n[mcp_servers.${JSON.stringify(name)}]\ncommand = ${JSON.stringify(command)}\nargs = ${JSON.stringify(args)}`);
}

async function doctor(config: Config) {
  const rows: Array<{ check: string; result: string }> = [];
  let failed = false;
  async function check(name: string, run: () => Promise<string>) {
    try {
      rows.push({ check: name, result: await run() });
    } catch (error) {
      failed = true;
      rows.push({ check: name, result: error instanceof ToolError ? error.message : generalError });
    }
  }

  const rpc = config.rpc();
  await check("Chain", async () => String(await rpc.verifyChain()));
  await check("Latest block", async () => String(BigInt((await rpc.head()).number)));
  await check("Deployment code", async () => {
    const deployment = await config.deployment();
    if (!deployment) throw new ToolError(errors.deployment);
    const block = await rpc.head();
    await rpc.checkCode(deployment, block.number);
    const impl = decodeFunctionResult({ abi: factoryAbi, functionName: "portImpl",
      data: await rpc.call(deployment.factory, encodeFunctionData({ abi: factoryAbi, functionName: "portImpl" }), block.number) });
    const factory = decodeFunctionResult({ abi: registryAbi, functionName: "portFactory",
      data: await rpc.call(deployment.registry, encodeFunctionData({ abi: registryAbi, functionName: "portFactory" }), block.number) });
    const [, , , lensImpl, lensUsdc] = decodeFunctionResult({ abi: lensAbi, functionName: "getFactoryState",
      data: await rpc.call(deployment.lens, encodeFunctionData({ abi: lensAbi, functionName: "getFactoryState" }), block.number) });
    if (getAddress(impl) !== deployment.impl || getAddress(factory) !== deployment.factory ||
        getAddress(lensImpl) !== deployment.impl || getAddress(lensUsdc) !== usdc) throw new ToolError(errors.code);
    return "4 contracts available · clone runtime " + keccak256(cloneRuntime(deployment.impl));
  });
  await check("Route data", async () => {
    const data = await new Routes(config).get();
    return `${data.routes.length} routes at block ${data.meta.head.block}`;
  });
  console.table(rows);
  if (failed) process.exitCode = 1;
}

async function start(config: Config) {
  const { createTools } = await import("./tools.js");
  const tools = createTools(config);
  const server = new Server({ name: config.name, version: config.version }, { capabilities: { tools: {} } });
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: tools.map(tool => tool.definition) }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    const tool = tools.find(item => item.definition.name === params.name);
    try {
      if (!tool) throw new ToolError("Unknown tool.");
      const result = await tool.call(params.arguments ?? {});
      return { content: [], structuredContent: result as Record<string, unknown> };
    } catch (error) {
      const message = error instanceof ToolError ? error.message : generalError;
      return { content: [{ type: "text", text: message }], isError: true, structuredContent: { error: message } };
    }
  });

  // Keep the stdio transport for protocol messages only.
  const shutdown = () => { void server.close().finally(() => process.exit(0)); };
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);
  process.stdin.once("end", shutdown);
  await server.connect(new StdioServerTransport());
  process.stderr.write("MCP server ready.\n");
}

async function main() {
  const config = await configuration();
  const args = process.argv.slice(2);
  if (args.length === 0) return start(config);
  if (args.length === 1) {
    if (args[0] === "--help") return help(config);
    if (args[0] === "init") return init(config);
    if (args[0] === "doctor") return doctor(config);
  }
  process.stderr.write("Unknown command. Run with --help.\n");
  process.exitCode = 1;
}

main().catch(() => {
  process.stderr.write(generalError + "\n");
  process.exitCode = 1;
});
