import { mkdir, readFile, writeFile } from "node:fs/promises";

const root = new URL("../", import.meta.url);
const read = async path => JSON.parse(await readFile(new URL(path, root), "utf8"));
const write = async (path, value) => writeFile(new URL(path, root), JSON.stringify(value, null, 2) + "\n");
const release = await read("release.json");
const { registryDescription } = release;
if (registryDescription !== undefined && (typeof registryDescription !== "string" ||
    !registryDescription.trim() || [...registryDescription].length > 100)) {
  process.stderr.write("registryDescription must be a nonblank string of at most 100 characters.\n");
  process.exit(1);
}
const deploymentKeys = ["chainId", "factory", "impl", "registry", "lens"];
const textKeys = ["packageName", "binName", "mcpName", "repositoryUrl", "homepage", "dataUrl"];
const configured = (key, value) => key === "chainId" ? value === 99901 : typeof value === "string" && value.trim() !== "";
const ready = textKeys.every(key => configured(key, release[key])) &&
  deploymentKeys.every(key => configured(key, release.deployment?.[key]));
if (process.argv.includes("--publish") && !ready) {
  process.stderr.write("Publication requires a complete release configuration.\n");
  process.exit(1);
}

const pkg = await read("package.json");
const name = release.packageName ?? ["dev", "unpublished"].join("-");
const bin = release.binName ?? name;
pkg.name = name;
pkg.private = !ready;
pkg.bin = { [bin]: "dist/server.js" };
if (release.mcpName) pkg.mcpName = release.mcpName;
else delete pkg.mcpName;
if (release.repositoryUrl) pkg.repository = { type: "git", url: release.repositoryUrl, directory: "mcp" };
else delete pkg.repository;
if (release.homepage) pkg.homepage = release.homepage;
else delete pkg.homepage;
await write("package.json", pkg);

let lock;
try {
  lock = await read("package-lock.json");
} catch (error) {
  if (error.code !== "ENOENT") throw error;
}
if (lock) {
  lock.name = name;
  lock.version = pkg.version;
  lock.packages[""].name = name;
  lock.packages[""].version = pkg.version;
  lock.packages[""].bin = pkg.bin;
  await write("package-lock.json", lock);
}

const registry = {
  $schema: "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
  name: release.mcpName, description: registryDescription ?? pkg.description, version: pkg.version,
  ...(release.repositoryUrl ? { repository: { url: release.repositoryUrl, source: "github" } } : {}),
  packages: [{
    registryType: "npm", identifier: pkg.name, version: pkg.version, transport: { type: "stdio" },
    environmentVariables: [
      { name: "DMA_RPC_URL", description: "Primary Elysium RPC. Defaults to the official endpoint.", isRequired: false },
      { name: "DMA_RPC_FALLBACK", description: "Fallback Elysium RPC. Defaults to a free public endpoint.", isRequired: false },
    ],
  }],
};
await write("release/server.json", registry);
await write("release/plugin.json", {
  name: bin, version: pkg.version, description: pkg.description,
  mcpServers: { [bin]: { command: "npx", args: ["-y", `${pkg.name}@${pkg.version}`] } },
});

await mkdir(new URL("dist/", root), { recursive: true });
await write("dist/settings.json", {
  dataUrl: release.dataUrl,
  deployment: deploymentKeys.every(key => configured(key, release.deployment?.[key])) ? release.deployment : null,
});
