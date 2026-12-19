"""Build-time smoke checks for the selected guest profile."""

import asyncio
import json
import os
import tempfile
from importlib.resources import files
from pathlib import Path

from .tools import WorkspaceTools


def manifest() -> dict:
    return json.loads(files("coding_agent").joinpath("image.json").read_text(encoding="utf-8"))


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


CHECKS = {}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(smoke())))
