"""Compare complete ABI fixtures with real CREATE2 clones and a local browser."""
import html
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from eth_abi import decode, encode
from eth_utils import keccak

from test_abi import ROOT, SPEC, forge_logs


def vectors():
    fixture = json.loads((ROOT / "test/fixtures/orders.json").read_text())
    rows = forge_logs("testSolidityVectors")
    if len(rows) != len(fixture["vectors"]) or fixture["canonicalType"] != SPEC:
        raise RuntimeError("missing vectors")
    clones = []
    for (key, raw), vector in zip(rows, fixture["vectors"], strict=True):
        f, impl, salt, p, runtime = decode(["address", "address", "bytes32", "address", "bytes"], bytes.fromhex(raw))
        init = keccak(bytes.fromhex("3d602d80600a3d3981f3") + runtime)
        encoded = bytes.fromhex(vector["encoded"][2:])
        if (key != "clone" or len(runtime) != 45 or encode([SPEC], decode([SPEC], encoded)) != encoded
                or keccak(encoded) != salt or "0x" + keccak(b"\xff" + bytes.fromhex(f[2:]) + salt + init)[-20:].hex() != p):
            raise RuntimeError("invalid clone")
        clones.append(dict(factory=f, implementation=impl, salt="0x" + salt.hex(), port=p,
                           runtime=runtime.hex(), initHash="0x" + init.hex()))
    return fixture, clones


def main():
    source = (ROOT.parents[1] / "web/src/rhc/keccak.js").read_text()
    test = (ROOT / "script/browser_check.js").read_text()
    fixture, clones = vectors()
    invocation = "checkEncoder(" + json.dumps(fixture) + "," + json.dumps(clones) + ")"
    program = source + "\n" + test + "\n"
    node = subprocess.run(["node"], input=program + "console.log(JSON.stringify(" + invocation + "));",
                          text=True, capture_output=True, check=True)
    expected = json.loads(node.stdout)
    chromium = os.environ.get("CHROMIUM") or shutil.which("chromium")
    if not chromium:
        raise RuntimeError("Set CHROMIUM to a Chromium executable")
    with tempfile.TemporaryDirectory() as work:
        page = Path(work) / "check.html"
        page.write_text('<!doctype html><meta charset="utf-8"><body><script>\n' + program +
                        'document.body.textContent=JSON.stringify(' + invocation + ');</script></body>')
        run = subprocess.run([chromium, "--headless", "--no-first-run", "--disable-background-networking",
                              "--disable-gpu", "--disable-dev-shm-usage", "--user-data-dir=" + work,
                              "--dump-dom", page.as_uri()], capture_output=True, text=True, timeout=60)
        if run.returncode:
            raise RuntimeError(run.stderr[:500])
        result = json.loads(html.unescape(run.stdout.split("<body>")[1].split("</body>")[0]))
        if result != expected or result["checks"] == 0:
            raise RuntimeError("browser mismatch")
        print(subprocess.check_output([chromium, "--version"], text=True).strip())
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
