import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { abi, budget, checkJson, deposit, minimumDeposit, normalize, portOf, priceX36, slice, specType, ToolError,
  unpack, usdg } from "../dist/spec.js";
import { compare, quoteData } from "../dist/routes.js";
import { multicall, quoter } from "../dist/rpc.js";
import { keccak256, zeroAddress } from "../dist/viem.js";

const fixture = JSON.parse(await readFile(new URL("../../../contracts/rhc/test/fixtures/orders.json", import.meta.url)));
const [one, basket, wide, hook] = fixture.vectors.map(v => normalize(v.spec));

test("a failed inner quote gets its own gas allowance at the same block", async () => {
  const token = "0xf000000000000000000000000000000000000001";
  const head = { block: 123, timestamp: 200 };
  const routes = [500, 3000, 10000].map(fee => {
    const id = keccak256(abi("address,address,uint24,int24,address", [usdg, token, fee, 10, zeroAddress]));
    return { token, decimals: 18, kind: "direct", id,
      pools: [{id, currency0: usdg, currency1: token, hooks: zeroAddress, fee, tickSpacing: 10}] };
  });
  const amount = 13924210n, tried = [];
  const rpc = {
    code: async () => "0xff",
    call: async (target, data, at) => {
      assert.equal(at, head);
      if (target === token) return abi("uint8", [18]);
      if (target === multicall) return abi("(bool,bytes)[]",
        [[[true, abi("uint256,uint256", [17n, 1234n])], [false, "0x"], [false, "0x"]]]);
      assert.equal(target, quoter);
      tried.push(data);
      if (data === quoteData(routes[2], amount)) throw new ToolError("reverted");
      return abi("uint256,uint256", [42n, 4930000n]);
    },
  };
  const best = await compare({ rpc, head }, routes, token, amount);
  assert.deepEqual(tried, routes.slice(1).map(r => quoteData(r, amount)));
  assert.deepEqual(best.alternatives.map(q => q.amountOutRaw), ["17", "42", null]);
  assert.equal(best.route.id, routes[1].id);
});

test("JSON input preserves integer precision and one occurrence of each field", () => {
  for (const literal of ["1.0", "0.000", "4663.0000000000001", "1e2", "-0", "9007199254740993"]) {
    const text = '{"input":{"n":' + literal + '}}';
    assert.doesNotThrow(() => JSON.parse(text));
    assert.throws(() => checkJson(text), /invalid_integer/);
  }
  assert.throws(() => checkJson('{"legs":[{"n":1, "\\u006e" :2}]}'), /duplicate_field/);
  assert.doesNotThrow(() => checkJson(JSON.stringify({ value: "500.01", legs: [{n: 1}, {n: 2}],
    name: 'token \\ "3": {-9}', nonce: "9007199254740993" })));
});

test("canonical tuple, clone and salt", () => {
  assert.equal(fixture.canonicalType, specType);
  for (const v of fixture.vectors) {
    const actual = portOf(fixture.factory, fixture.implementation, v.spec);
    assert.deepEqual(unpack(actual.encoded), normalize(v.spec));
    assert.deepEqual(actual, { port: v.port.toLowerCase(), salt: v.salt, initHash: fixture.initHash, encoded: v.encoded });
  }
  assert.equal(wide.legs.length, 10);
  assert.equal(hook.legs[0].fee2, 0);
});

test("USDG decimal precision and uint boundaries", () => {
  for (const value of ["0.0000001", "1.1e3", "-0", "+1", "0x10", "1 ", " .5", "00", "1.", 1.2, true])
    assert.throws(() => deposit(value));
  assert.equal(deposit("13.974210"), 13974210n);
  assert.equal(priceX36("123.000000000000000000000009", 18), 123n*10n**24n+9n);
  assert.equal(priceX36("1.234567890123", 36), 1234567n);
  assert.throws(() => priceX36("1", 43));
  assert.throws(() => priceX36("0", 18));
  assert.throws(() => priceX36("1" + "0".repeat(78), 0));
  for (const [k,v] of Object.entries({ cancelSecret: "", version: 1, chainId: 99901, nonce: 2**53,
      deadline: String(2n**64n), minDepositTotal: 1.5, maxDepositTotal: String(2n**128n),
      intervalSec: 2**32, stepDownBps: 1, slices: 25, cancelHash: "0x" + "00".repeat(32) }))
    assert.throws(() => normalize({ ...one, [k]: v }));
  for (const v of [-1, "-1", true, null, "", "1e3", "1 ", undefined]) assert.throws(() => normalize({ ...one, nonce: v }));
  for (const [k,v] of Object.entries({ fee1: 1, tickSpacing1: -1, tickSpacing2: 2**23, fee2: 2**24, weightBps: 0,
    maxPriceX36: String(2n**256n), token: one.inputToken, invalid: 0 }))
    assert.throws(() => normalize({ ...one, legs: [{ ...one.legs[0], [k]: v }] }));
});

test("allocation, price ladder and rounding", () => {
  assert.equal(budget(3, 50000n, 70000n), 170000n);
  assert.equal(budget(3, 50000n, 20000n), 150000n);
  assert.equal(minimumDeposit(14000001n,50000n,1,[10000]), 13860001n);
  assert.equal(minimumDeposit(14000000n,50000n,1,[10000],200), 13720000n);
  assert.equal(minimumDeposit(14000000n,50000n,1,[10000],0), 14000000n);
  assert.equal(minimumDeposit(60000n,0n,3,[1,9999],10000), 30000n);
  assert.equal(minimumDeposit(60000n,0n,3,[9999,1],10000), 6n);
  assert.throws(() => minimumDeposit(29999n,0n,3,[1,9999]));
  assert.throws(() => normalize({ ...basket, legs: [basket.legs[0], basket.legs[0]] }));
  const two = { ...one, slices: 2, intervalSec: 60, feeBudgetTotal: "150000" };
  assert.equal(normalize(two).slices, 2);
  assert.equal(normalize({ ...two, intervalSec: 0, stepDownBps: 50 }).slices, 2);
  assert.throws(() => normalize({ ...two, intervalSec: 59, stepDownBps: 49 }));
  assert.throws(() => normalize({ ...two, stepDownBps: 2001 }));
  assert.throws(() => normalize({ ...wide, stepDownBps: 435 }));
  const amounts = [0,1,2].map(n => slice(basket, 299450000n, n));
  assert.deepEqual(amounts.map(x => x.sliceInput), ["99816666","99816666","99816668"]);
  for (const x of amounts) {
    assert.equal(x.legInputs.reduce((s,n) => s + BigInt(n), 0n), BigInt(x.sliceInput));
    for (const [i,v] of x.nextRequiredOuts.entries()) {
      const out = BigInt(v), p = BigInt(x.caps[i]), exact = BigInt(x.legInputs[i])*10n**36n;
      assert.ok(out*p >= exact && (out-1n)*p < exact);
    }
  }
});
