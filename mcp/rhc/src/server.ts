#!/usr/bin/env node
import { Transform } from "node:stream";
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { CallToolRequestSchema, ListToolsRequestSchema } from "@modelcontextprotocol/sdk/types.js";
import { ZodError } from "zod";
import { deployment, Rpc } from "./rpc.js";
import { check, checkJson, ToolError } from "./spec.js";
import { tools } from "./tools.js";

function code(error: unknown) {
  return error instanceof ToolError ? error.message : error instanceof ZodError ? "invalid_data" : "unavailable";
}

function input() {
  let rest = Buffer.alloc(0);
  return process.stdin.pipe(new Transform({
    transform(chunk, _encoding, done) {
      rest = Buffer.concat([rest, chunk]);
      let end: number;
      while ((end = rest.indexOf(10)) >= 0) {
        const line = rest.toString("utf8", 0, end);
        rest = rest.subarray(end + 1);
        try {
          const message = JSON.parse(line);
          if (message?.method === "tools/call") {
            try { checkJson(line); }
            catch {
              this.push(JSON.stringify({ jsonrpc: "2.0", id: message.id, method: "tools/call",
                params: { name: "", arguments: {} } }) + "\n");
              continue;
            }
          }
          this.push(line + "\n");
        } catch { this.push(line + "\n"); }
      }
      if (rest.length > 10 * 1024 * 1024) return done(new ToolError("input_too_large"));
      done();
    },
  }));
}

async function start() {
  const d = await deployment(process.env.DMA_DEPLOYMENT);
  const rpc = new Rpc(process.env.DMA_RPC_URL);
  const server = new Server({ name: "@dma-run/mcp", version: "0.2.0" }, { capabilities: { tools: {} } });
  server.setRequestHandler(ListToolsRequestSchema, () => ({ tools: tools.map(t => t.definition) }));
  server.setRequestHandler(CallToolRequestSchema, async ({ params }) => {
    try {
      check(params.name !== "", "invalid_input");
      const tool = tools.find(t => t.definition.name === params.name);
      check(tool, "unknown_tool");
      if (params.name === "dma_build_cancel_calldata" && params.arguments?.ticket) {
        const ticket = params.arguments.ticket as Record<string, unknown>;
        check(ticket.chainId === 4663 && ticket.version === 2, "wrong_chain_or_version");
      }
      const current = await deployment(process.env.DMA_DEPLOYMENT);
      check(current.deploymentId === d.deploymentId, "wrong_deployment");
      const ctx = await rpc.verify(d, process.env.DMA_DATA_FILE);
      const result = await tool.call(ctx, params.arguments ?? {});
      if (params.name !== "dma_compile_port") await rpc.canonical(ctx.head);
      return { content: [], structuredContent: result as Record<string, unknown> };
    } catch (error) {
      const reason = code(error);
      return { isError: true, content: [{ type: "text", text: reason }], structuredContent: { error: reason } };
    }
  });
  const stop = () => { void server.close().finally(() => process.exit(0)); };
  process.once("SIGTERM", stop);
  process.once("SIGINT", stop);
  process.stdin.once("end", stop);
  await server.connect(new StdioServerTransport(input()));
}

start().catch(error => {
  process.stderr.write(code(error) + "\n");
  process.exitCode = 1;
});
