import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile, stat, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { decodeFunctionData, encodeFunctionData, encodeFunctionResult, keccak256, zeroAddress } from "viem";
import { abi as factory } from "../dist/contracts/PortFactory.js";
import { abi as registry } from "../dist/contracts/PortRegistry.js";
import { abi as lens } from "../dist/contracts/PortLens.js";
import { abi as portAbi } from "../dist/contracts/Port.js";
import { quoterAbi } from "../dist/contracts/uniswap.js";
import { cloneRuntime, contractSpec, usdc } from "../dist/spec.js";
import { addr, compileInput, connect, data, deployment, entry, envSettings, failure,
  listener, methods, other, success, temporary, token } from "./helpers.mjs";

const snapshotUrl = new URL("./fixtures/tools-list.json", import.meta.url);

async function fixture(t) {
  const files = await temporary(t);
  const requests = [];
  const sockets = new Set();
  const control = { deployed: false, status: 0, balance: 0n, rpcMode: "", missing: undefined, chip: undefined };
  const pass = async (q, req) => {
    sockets.add(req.socket.remoteFamily);
    assert.equal(req.headers["user-agent"], "dma");
    assert.ok(methods.includes(q.method));
    requests.push(q.method);
    if (control.rpcMode === "retry" && requests.length <= 3) {
      return [
        { status: 429 }, failure(q, -32017, "redacted"), failure(q, -32005, "redacted"),
      ][requests.length - 1];
    }
    if (control.rpcMode === "http5xx") return { status: 503, text: "" };
    if (q.method === "eth_chainId") return control.rpcMode === "wrongChain" ?
      success(q, "0x1") : success(q, "0x1863d");
    if (q.method === "eth_getBlockByNumber") return success(q, { number: "0x64", timestamp: "0xc8" });
    if (q.method === "eth_getCode") {
      const [address] = q.params;
      const code = address === control.chip?.port && control.deployed ? cloneRuntime(deployment.impl) :
        Object.values(deployment).includes(address) && address !== control.missing ? "0x6000" : "0x";
      return success(q, code);
    }
    const [{ to, data: calldata }, block] = q.params;
    assert.equal(block, "0x64");
    if (control.rpcMode === "null") return success(q, null);
    if (control.rpcMode === "blank") return { text: "" };
    if (control.rpcMode === "revert") return failure(q, 3, "execution reverted with untrusted text");
    if (control.rpcMode === "error") return failure(q, -32602, "untrusted upstream text");
    if (to === deployment.factory) return success(q, encodeFunctionResult({
      abi: factory, functionName: "portImpl", result: deployment.impl,
    }));
    if (to === deployment.registry) return success(q, encodeFunctionResult({
      abi: registry, functionName: "portFactory", result: deployment.factory,
    }));
    if (to === deployment.lens) {
      const { functionName, args } = decodeFunctionData({ abi: lens, data: calldata });
      if (functionName === "getFactoryState") return success(q, encodeFunctionResult({
        abi: lens, functionName, result: [zeroAddress, addr(88), 0n, deployment.impl, usdc, addr(89)],
      }));
      if (functionName === "getAddressProfile") return success(q, encodeFunctionResult({
        abi: lens, functionName, result: [args[0] === control.chip?.port && control.deployed ? 45n : 0n,
          false, zeroAddress, 10n ** 18n, 1_000_000n, 0n],
      }));
      const { port, salt, spec } = control.chip;
      const { status, deployed, balance } = control;
      const base = { port, status, done: 0, slices: spec.slices, usdcBalance: balance,
        deadline: BigInt(spec.deadline), nextDueAt: deployed ? 201n : 0n, lastBurstAt: 0n };
      if (functionName === "getPortsBatch") return success(q, encodeFunctionResult({
        abi: lens, functionName, result: [{ ...base, isPort: true, recipient: spec.recipient, refundTo: spec.refundTo }],
      }));
      const total = BigInt(spec.principalTotal) + BigInt(spec.feeBudgetTotal);
      return success(q, encodeFunctionResult({ abi: lens, functionName, result: {
        ...base, salt, deployed, isPort: deployed, state: status ? status + 1 : Number(balance >= total),
        requiredTotal: total, activatedAt: deployed ? 201n : 0n, specValid: true, latchRequired: spec.slices > 1,
        latchSatisfied: false,
      } }));
    }
    const { args } = decodeFunctionData({ abi: quoterAbi, data: calldata });
    assert.equal(args[0].exactCurrency.toLowerCase(), usdc.toLowerCase());
    assert.equal(args[0].path[0].intermediateCurrency, zeroAddress);
    return success(q, encodeFunctionResult({
      abi: quoterAbi, functionName: "quoteExactInput", result: [500_000_001n, 80_000n],
    }));
  };

  const primary = await listener(pass);
  const fallback = await listener((q, req) => {
    assert.equal(req.socket.remoteFamily, "IPv4");
    if (control.rpcMode === "http5xx") control.rpcMode = "";
    return pass(q, req);
  });
  const env = envSettings({ DMA_DEPLOYMENT: files.configPath, DMA_DATA_FILE: files.dataPath,
    DMA_RPC_URL: primary.url, DMA_RPC_FALLBACK: fallback.url });
  const open = async (overrides = {}) => {
    const sdk = await connect({ ...env, ...overrides });
    t.after(() => sdk.close());
    const call = (name, args) => sdk.client.callTool({ name: "dma_" + name, arguments: args });
    return { sdk, call };
  };
  t.after(() => Promise.all([primary.close(), fallback.close()]));
  return { ...files, open, env, control, requests, sockets };
}

function checkError(result, message) {
  assert.equal(result.isError, true);
  assert.deepEqual(result.structuredContent, { error: message });
}

test("stdio lists the fixed tool schemas and filters route data", async t => {
  const f = await fixture(t);
  const { sdk, call } = await f.open();
  const live = (await sdk.client.listTools()).tools;
  assert.deepEqual(live, JSON.parse(await readFile(snapshotUrl, "utf8")));
  const listed = (await call("list_routes", { query: "second", hooks: "only", minN24: 15 })).structuredContent;
  assert.equal(listed.routes[0].addr, other);
  assert.deepEqual(listed.routes[0].h24, { raw: "7000000000000000000", formatted: "7" });
  assert.equal(listed.routes[0].q[0].raw, "1000000");
  assert.equal(listed.routes[0].q[1], null);
  assert.equal(listed.head.block, 100);
  await writeFile(f.dataPath, JSON.stringify({ ...data, routes: [] }));
  assert.equal((await call("list_routes", {})).structuredContent.routes.length, 2);
  assert.deepEqual([...f.sockets], ["IPv4"]);
  assert.equal(f.requests.filter(method => method === "eth_chainId").length, 2);
  assert.equal(f.requests.filter(method => method === "eth_getCode").length, 8);
  const noData = await f.open({ DMA_DATA_FILE: "", DMA_DATA_URL: "" });
  checkError(await noData.call("list_routes", {}), "Route data source is not configured.");
});

test("quote preserves integer remainders and handles upstream conditions", async t => {
  const f = await fixture(t);
  const { call } = await f.open();
  const args = { principalUsdc: "0.000023", slices: 2, legs: [{ token }, { token: other }] };
  const quote = (await call("quote_route", args)).structuredContent;
  assert.equal(quote.blockNumber, "100");
  assert.deepEqual(quote.legs.map(leg => leg.inputPerSlice.raw), ["5", "6"]);
  assert.equal(quote.legs[0].minOutPerSlice.raw, "490000000");
  f.control.rpcMode = "revert";
  const nullQuote = (await call("quote_route", args)).structuredContent;
  assert.ok(nullQuote.legs.every(leg => leg.quote === null && leg.minOutPerSlice === null));
  for (const mode of ["null", "blank"]) {
    f.control.rpcMode = mode;
    checkError(await call("quote_route", args), "RPC response is unknown.");
  }
  f.control.rpcMode = "error";
  checkError(await call("quote_route", args), "RPC read failed.");
  f.control.rpcMode = "wrongChain";
  checkError(await call("quote_route", args), "Expected Elysium chain 99901.");
  f.requests.length = 0;
  f.control.rpcMode = "retry";
  assert.ok(!(await call("quote_route", args)).isError);
  assert.ok(f.requests.filter(method => method === "eth_chainId").length >= 4);
  f.control.rpcMode = "http5xx";
  assert.ok(!(await call("quote_route", args)).isError);
  f.control.missing = deployment.impl;
  checkError(await call("quote_route", args), "Deployment code is missing or does not match.");
});

test("compile isolates the ticket and checks fixed errors", async t => {
  const f = await fixture(t);
  const { call } = await f.open();
  const target = join(f.dir, "private", "ticket.json");
  const cli = spawn(process.execPath, [entry], { env: f.env, stdio: ["pipe", "pipe", "pipe"] });
  t.after(() => { if (cli.exitCode === null) cli.kill("SIGTERM"); });
  let raw = "";
  let stderr = "";
  cli.stdout.on("data", chunk => { raw += String(chunk); });
  cli.stderr.on("data", chunk => { stderr += String(chunk); });
  cli.stdin.write(JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/call",
    params: { name: "dma_compile_port", arguments: { ...compileInput, ticketFile: target } } }) + "\n");
  const until = Date.now() + 5000;
  while (!raw.includes("\n") && Date.now() < until) await new Promise(resolve => setTimeout(resolve, 10));
  const result = JSON.parse(raw.trim()).result.structuredContent;
  const file = JSON.parse(await readFile(target, "utf8"));
  assert.equal(keccak256(file.cancelSecret), result.spec.cancelHash);
  assert.equal((await stat(target)).mode & 0o777, 0o600);
  assert.equal((await stat(join(f.dir, "private"))).mode & 0o777, 0o700);
  assert.equal(result.ticketFile, target);
  assert.equal(Object.hasOwn(result, "cancelTicket"), false);
  assert.ok(!raw.includes(file.cancelSecret) && !stderr.includes(file.cancelSecret));
  assert.equal(result.spec.deadline, "86900");
  assert.equal(result.encodedBytes, 768);
  assert.equal(result.exactUsdcToSend.raw, "25250000");
  assert.equal(result.announceCalldata, encodeFunctionData({
    abi: registry, functionName: "announce", args: [contractSpec(result.spec)],
  }));
  checkError(await call("compile_port", { ...compileInput, ticketFile: target }), "Cancel ticket file could not be created.");
  checkError(await call("compile_port", { ...compileInput, recipient: zeroAddress }), "InvalidSpec");
  checkError(await call("compile_port", { ...compileInput, legs: [{ ...compileInput.legs[0], minOutPerSlice: "0" }] }), "ZeroMinOut");
  checkError(await call("compile_port", { ...compileInput, execFeeUsdc: "68056473384187692692674921486353.642292" }), "BudgetTooSmall");
  const twoLegs = (a, b) => ({ ...compileInput, legs: [
    { token: data.routes[0].addr, weightBps: a, minOutPerSlice: "1" },
    { token: data.routes[1].addr, weightBps: b, minOutPerSlice: "1" }] });
  checkError(await call("compile_port", twoLegs(6000, 6000)), "InvalidSpec");
  checkError(await call("compile_port", twoLegs(5000, 4998)), "InvalidSpec");
  const rounded = (await call("compile_port", twoLegs(3333, 6666))).structuredContent;
  assert.deepEqual(rounded.spec.legs.map(leg => leg.weightBps), [3333, 6667]);
  assert.ok(JSON.parse(await readFile(target, "utf8")).cancelSecret === file.cancelSecret);
  const fresh = (await call("compile_port", compileInput)).structuredContent;
  assert.ok(fresh.spec.cancelHash !== result.spec.cancelHash);
  assert.ok(keccak256(fresh.cancelTicket.cancelSecret) === fresh.spec.cancelHash);
  cli.kill("SIGTERM");
  await once(cli, "exit");
});

test("trace and cancellation use the snapshot and correct call target", async t => {
  const f = await fixture(t);
  const { call } = await f.open();
  const { structuredContent: compiled } = await call("compile_port", compileInput);
  const { spec, cancelTicket, port } = compiled;
  f.control.chip = compiled;
  const invalidCancel = { spec, cancelTicket: "0x" + "00".repeat(32) };
  checkError(await call("build_cancel_calldata", invalidCancel), "Cancel ticket does not match the order.");
  checkError(await call("trace", { address: addr(99), spec }), "Invalid input.");
  const zero = (await call("trace", { spec })).structuredContent;
  assert.deepEqual(zero.state, { name: "COMPILED", number: 0 });
  assert.equal(zero.latchRequired, true);
  assert.equal(zero.latchSatisfied, false);
  assert.equal((await call("trace", { address: addr(99) })).structuredContent.classification, "EOA");
  f.control.balance = 2000n;
  const idle = (await call("build_cancel_calldata", { spec, cancelTicket })).structuredContent;
  assert.equal(idle.to, deployment.factory);
  assert.equal(idle.keeperFee.raw, "2000");
  assert.equal(idle.refund.raw, "0");
  assert.equal(idle.data, encodeFunctionData({
    abi: factory, functionName: "cancel", args: [contractSpec(spec), cancelTicket.cancelSecret],
  }));
  assert.ok(!Object.hasOwn(idle, "cancelTicket"));
  Object.assign(f.control, { deployed: true, status: 1, balance: 25_250_000n });
  const active = (await call("build_cancel_calldata", { spec, cancelTicket })).structuredContent;
  assert.equal(active.to, port);
  assert.equal(active.refund.raw, "25200000");
  assert.equal(active.keeperFee.raw, "50000");
  assert.equal(active.data, encodeFunctionData({ abi: portAbi, functionName: "cancel", args: [cancelTicket.cancelSecret] }));
  assert.equal((await call("trace", { address: port })).structuredContent.port.status, "ACTIVE");
  f.control.status = 3;
  checkError(await call("build_cancel_calldata", { spec, cancelTicket }), "Order has already ended.");
});

async function cli(args, env) {
  const child = spawn(process.execPath, [entry, ...args], { env, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  child.stdout.on("data", chunk => { stdout += String(chunk); });
  const [code] = await once(child, "close");
  return { code, stdout };
}

test("CLI init and doctor show configuration and failures", async t => {
  const f = await fixture(t);
  const init = await cli(["init"], f.env);
  for (const client of ["Claude Code", "Claude Desktop", "Cursor", "Codex"]) assert.ok(init.stdout.includes(client));
  assert.equal(init.code, 0);
  const doctor = await cli(["doctor"], f.env);
  assert.equal(doctor.code, 0);
  assert.match(doctor.stdout, /99901/);
  assert.ok(doctor.stdout.includes(keccak256(cloneRuntime(deployment.impl))));
  const unavailable = await cli(["doctor"], { ...f.env, DMA_DEPLOYMENT: "" });
  assert.equal(unavailable.code, 1);
  assert.match(unavailable.stdout, /Deployment is not configured/);
});

test("ten ready servers exit on their own signal", { timeout: 15_000 }, async () => {
  for (let i = 0; i < 10; i++) {
    const child = spawn(process.execPath, [entry], { env: envSettings(), stdio: ["pipe", "pipe", "pipe"] });
    const itsExit = once(child, "exit");
    const ready = once(child.stderr, "data");
    try {
      const [line] = await Promise.race([ready, itsExit]);
      assert.match(String(line), /MCP server ready/);
      child.kill(i % 2 ? "SIGTERM" : "SIGINT");
      assert.deepEqual(await itsExit, [0, null]);
    } finally {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    }
  }
});
