import { strict as assert } from "node:assert";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import test from "node:test";
import { compileBudget, encodeOrder, minimumBudget, specSchema, uint128Max, validateSpec } from "../dist/spec.js";

const bytes = readFileSync(new URL("./fixtures/spec_vectors.json", import.meta.url));
const { vectors } = JSON.parse(bytes);

test("fixed vectors match ABI bytes, salt, init code hash and port", () => {
  assert.equal(createHash("sha256").update(bytes).digest("hex"),
    "95f9ddfb5d2a088556ebeb4349f4f37b643c96e842f99638e910495b15da7bc5");
  assert.equal(vectors.length, 5);
  for (const v of vectors) {
    const result = encodeOrder(specSchema.parse(v.spec), v.factory, v.implementation);
    assert.deepEqual(result, { encoded: v.encoded, salt: v.salt, initHash: v.initHash, port: v.port });
  }
});

test("budget boundary, cancellation-bound case and uint128 overflow", () => {
  const valid = specSchema.parse(vectors[0].spec);
  const min = minimumBudget(5, 50_000n, 50_000n);
  assert.equal(min, 250_000n);
  for (const delta of [-1n, 0n, 1n]) {
    const run = () => validateSpec({ ...valid, feeBudgetTotal: String(min + delta) });
    if (delta < 0n) assert.throws(run, { message: "BudgetTooSmall" });
    else assert.doesNotThrow(run);
  }
  assert.equal(compileBudget(5, 50_000n, 80_000n), 280_000n);
  assert.equal(compileBudget(1, uint128Max, uint128Max), uint128Max);
  assert.throws(() => compileBudget(24, uint128Max, uint128Max), { message: "BudgetTooSmall" });
  assert.throws(() => compileBudget(0, 0n, 0n), { message: "InvalidSpec" });
});
