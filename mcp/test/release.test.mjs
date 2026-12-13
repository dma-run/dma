import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = fileURLToPath(new URL("../", import.meta.url));
const json = async path => JSON.parse(await readFile(path, "utf8"));
const privateName = ["dev", "unpublished"].join("-");

test("metadata is generated from one release configuration", async t => {
  const pkg = await json(join(root, "package.json"));
  const lock = await json(join(root, "package-lock.json"));
  const release = await json(join(root, "release.json"));
  const complete = Object.values(release).every(value => value !== null) &&
    Object.values(release.deployment).every(value => value !== null);
  const registry = await json(join(root, "release/server.json"));
  const plugin = await json(join(root, "release/plugin.json"));
  assert.equal(pkg.name, release.packageName ?? privateName);
  assert.equal(pkg.private, !complete);
  assert.equal(pkg.mcpName, release.mcpName ?? undefined);
  const bin = release.binName ?? pkg.name;
  assert.deepEqual(pkg.bin, { [bin]: "dist/server.js" });
  assert.equal(registry.name, release.mcpName);
  assert.equal(registry.description, release.registryDescription ?? pkg.description);
  assert.equal(registry.packages[0].identifier, pkg.name);
  assert.equal(plugin.name, bin);
  assert.equal(plugin.description, pkg.description);
  assert.deepEqual(plugin.mcpServers[bin].args, ["-y", pkg.name + "@" + pkg.version]);
  assert.equal(lock.name, pkg.name);
  assert.equal(lock.packages[""].name, pkg.name);
  assert.deepEqual(lock.packages[""].bin, pkg.bin);

  const dir = await mkdtemp(join(tmpdir(), "ports-release-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  for (const sub of ["scripts", "release"]) await mkdir(join(dir, sub));
  for (const file of ["package.json", "package-lock.json", "scripts/sync-release.mjs"]) {
    await copyFile(join(root, file), join(dir, file));
  }
  const generator = join(dir, "scripts/sync-release.mjs");
  const releasePath = join(dir, "release.json");
  const writeRelease = value => writeFile(releasePath, JSON.stringify(value));
  await writeRelease({ ...release, dataUrl: null });
  const denied = spawnSync(process.execPath, [generator, "--publish"], { encoding: "utf8" });
  assert.equal(denied.status, 1);
  assert.match(denied.stderr, /requires a complete release configuration/);
  const domain = ["release", "invalid"].join(".");
  const demo = {
    packageName: ["ports", "release", "test"].join("-"),
    binName: ["cli", "release", "test"].join("-"),
    mcpName: ["io.github.release-test", "ports"].join("/"),
    repositoryUrl: "https://github.com/" + ["release-test", "ports"].join("/"),
    homepage: "https://" + domain,
    dataUrl: "https://" + domain + "/routes.json",
    deployment: { chainId: 99901, factory: "0x" + "11".repeat(20), impl: "0x" + "22".repeat(20),
      registry: "0x" + "33".repeat(20), lens: "0x" + "44".repeat(20) },
  };
  await writeRelease(demo);
  execFileSync(process.execPath, [generator, "--publish"]);
  const generated = await json(join(dir, "package.json"));
  assert.equal(generated.private, false);
  assert.equal(generated.name, demo.packageName);
  assert.deepEqual(generated.bin, { [demo.binName]: "dist/server.js" });
  assert.equal(generated.mcpName, demo.mcpName);
  assert.equal(generated.repository.url, demo.repositoryUrl);
  assert.equal(generated.homepage, demo.homepage);
  assert.deepEqual(await json(join(dir, "dist/settings.json")), { dataUrl: demo.dataUrl, deployment: demo.deployment });
  const serverPath = join(dir, "release/server.json");
  const pluginPath = join(dir, "release/plugin.json");
  const fallback = await json(serverPath);
  const demoPlugin = await json(pluginPath);
  assert.equal(fallback.name, demo.mcpName);
  assert.equal(fallback.description, pkg.description);
  assert.deepEqual(demoPlugin.mcpServers[demo.binName].args, ["-y", demo.packageName + "@" + pkg.version]);
  assert.equal(demoPlugin.description, pkg.description);

  const boundary = "x".repeat(99) + "\u{10000}";
  for (const flags of [[], ["--publish"]]) {
    await writeRelease({ ...demo, registryDescription: boundary });
    execFileSync(process.execPath, [generator, ...flags]);
    assert.deepEqual(await json(serverPath), { ...fallback, description: boundary });
    assert.deepEqual(await json(pluginPath), demoPlugin);
    assert.deepEqual(await json(join(dir, "package.json")), generated);
    for (const invalid of ["", " \t\n", null, 10, boundary + "x"]) {
      await writeRelease({ ...demo, registryDescription: invalid });
      const bad = spawnSync(process.execPath, [generator, ...flags], { encoding: "utf8" });
      assert.equal(bad.status, 1);
      assert.match(bad.stderr, /registryDescription/);
      assert.deepEqual(await json(serverPath), { ...fallback, description: boundary });
    }
  }
});
