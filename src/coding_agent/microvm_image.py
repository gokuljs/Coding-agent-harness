"""Build-time smoke checks for the selected guest profile."""

import asyncio
import json
import os
import shutil
from importlib.util import find_spec
import tempfile
from importlib.resources import files
from pathlib import Path

from .feedback.execution.processes import ProcessManager
from .tools import WorkspaceTools


def manifest() -> dict:
    return json.loads(files("coding_agent").joinpath("image.json").read_text(encoding="utf-8"))


LAYERS = {
    "python": ("pyright-langserver", "pyright", "ruff", "pytest"),
    "web": ("node", "bun", "typescript-language-server", "tsc", "eslint"),
    "go": ("go", "gopls", "golangci-lint"),
    "rust": ("rust-analyzer", "cargo", "cargo-clippy"),
}


def health():
    try:
        image = manifest()
    except FileNotFoundError:
        return {"ready": True}  # Legacy runner without a profile.
    available = [
        name for name in image["layers"]
        if all(shutil.which(command, path="/usr/local/bin:/usr/bin:/bin") for command in LAYERS[name])
        and (name != "web" or find_spec("playwright") is not None)
    ]
    return {"ready": True, "profile": image["profile"], "layers": available}


async def base_checks(root: Path):
    tools = WorkspaceTools(root)
    try:
        write = await tools.prepare("write", {"path": "fixture.txt", "content": "ok"})
        await write.execute()
        bash = await tools.prepare("bash", {"command": "cat fixture.txt"})
        if "ok" not in await bash.execute():
            raise RuntimeError("Guest shell could not read the fixture.")
        child = await tools.runtime.processes.start("probe", ["bash", "-c", "read line; echo $line"])
        if await child.communicate(b"check\n") != (b"check\n", b"") or child.returncode:
            raise RuntimeError("Guest process failed a round trip.")
    finally:
        await tools.runtime.close()
    return ["files", "bash", "processes"]


async def smoke():
    if os.geteuid() == 0:
        raise PermissionError("Run guest checks as cipher.")
    image = manifest()
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        async with asyncio.timeout(120):
            checks = await base_checks(root)
            for layer in image["layers"]:
                checks.extend(await CHECKS[layer](root))
        return {"profile": image["profile"], "checks": checks}


async def commands(root, *checks):
    manager = ProcessManager(root)
    names = []
    try:
        for command in checks:
            child = await manager.start(command[0], command)
            stdout, stderr = await child.communicate()
            if child.returncode:
                raise RuntimeError(f"{command[0]} failed its image check: {(stdout + stderr)[-1024:]!r}")
            await manager.stop(command[0])
            names.append(command[0])
    finally:
        await manager.close()
    return names


async def python_checks(root):
    (root / "test_smoke.py").write_text("def test_values() -> None:\n    assert 1 + 1 == 2\n")
    return await commands(
        root, ["pyright", "test_smoke.py"], ["ruff", "check", "test_smoke.py"], ["pytest", "-q", "test_smoke.py"],
    )


async def web_checks(root):
    from .feedback.providers.browser_probe import probe

    (root / "smoke.ts").write_text("const value: number = 42;\n")
    (root / "smoke.js").write_text("if (1 + 1 !== 2) throw Error();\n")
    checks = await commands(
        root, ["node", "smoke.js"], ["bun", "smoke.js"], ["tsc", "--noEmit", "smoke.ts"],
        ["typescript-language-server", "--version"], ["eslint", "--no-config-lookup", "smoke.js"],
    )
    result = await probe()
    if result["status"] != "passed":
        raise RuntimeError(f"Chromium unavailable in this image: {result['reason']}")
    return [*checks, "chromium"]


async def go_checks(root):
    (root / "go.mod").write_text("module example.org/smoke\n\ngo 1.22\n")
    (root / "fixture.go").write_text("package smoke\n\nfunc Value() int { return 42 }\n")
    (root / "fixture_test.go").write_text(
        'package smoke\n\nimport "testing"\n\nfunc TestValue(t *testing.T) {\n'
        '\tif Value() != 42 {\n\t\tt.Fatal("wrong value")\n\t}\n}\n'
    )
    return await commands(
        root, ["gopls", "version"], ["go", "build", "./..."], ["go", "test", "./..."],
        ["golangci-lint", "run", "./..."],
    )


async def rust_checks(root):
    (root / "Cargo.toml").write_text('[package]\nname="smoke"\nversion="0.1.0"\nedition="2021"\n')
    (root / "src").mkdir()
    (root / "src/lib.rs").write_text(
        "pub fn value() -> usize { 42 }\n#[test] fn check() { assert_eq!(value(), 42); }\n"
    )
    return await commands(
        root, ["rust-analyzer", "--version"], ["cargo", "check", "--offline"],
        ["cargo", "clippy", "--offline"], ["cargo", "test", "--offline"],
    )


CHECKS = {"python": python_checks, "web": web_checks, "go": go_checks, "rust": rust_checks}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(smoke())))
