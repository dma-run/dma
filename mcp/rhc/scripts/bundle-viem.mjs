import { readFile, readdir, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = new URL("../", import.meta.url);
const bundle = await build({
  absWorkingDir: fileURLToPath(root),
  entryPoints: ["dist/viem.js"],
  bundle: true,
  format: "esm",
  platform: "node",
  target: "node20",
  write: false,
  metafile: true,
  legalComments: "eof",
});

const included = new Set();
for (const output of Object.values(bundle.metafile.outputs)) {
  for (const [file, input] of Object.entries(output.inputs)) {
    if (!input.bytesInOutput) continue;
    const match = /^node_modules\/((?:@[^/]+\/)?[^/]+)\//.exec(file);
    if (match) included.add(match[1]);
  }
}
if (!included.has("viem") || included.has("ws")) throw new Error("Unexpected ABI bundle dependencies.");

const notices = [];
for (const name of [...included].sort()) {
  const directory = new URL(`node_modules/${name}/`, root);
  const files = await readdir(directory);
  const license = files.find(file => /^licen[cs]e(?:\..*)?$/i.test(file));
  if (!license) throw new Error(`Required license unavailable for ${name}.`);
  const pkg = JSON.parse(await readFile(new URL("package.json", directory), "utf8"));
  notices.push(`${name} ${pkg.version}\n\n${await readFile(new URL(license, directory), "utf8")}`);
}
await writeFile(new URL("dist/viem.js", root), bundle.outputFiles[0].text);
await writeFile(new URL("dist/THIRD_PARTY_LICENSES.txt", root), notices.join("\n\n"));
