"""Check the stored index identity before SocratiCode can use its embedding profile."""

import hashlib
import json
from http.client import HTTPConnection
from pathlib import Path
from uuid import UUID

from ..tools import WorkspaceTools


def collection(root: Path) -> str:
    # SocratiCode 1.16.2, src/config.ts, coreProjectId and collectionName.
    return "codebase_" + hashlib.sha256(str(root).encode()).hexdigest()[:12]


def _get(path: str) -> dict:
    """Read one point from the already running local Qdrant. Never follow redirects."""
    connection = HTTPConnection("127.0.0.1", 6333, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Missing index metadata.")
        data = response.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ValueError("Index metadata too large.")
        return json.loads(data)
    finally:
        connection.close()


def check_snapshot(tools: WorkspaceTools, model: str, dimensions: int) -> dict[str, str]:
    config = tools._read_snapshot(Path(".socraticode.json"))
    if config is not None:
        settings = json.loads(config.data)
        if not isinstance(settings, dict) or "projectId" in settings or settings.get("linkedProjects"):
            raise ValueError("Shared and linked projects are unsupported.")

    # Unlike codebase_status, the metadata point includes the original project path,
    # file hashes and actual embedding profile, even when the caller requests another.
    name = collection(tools.root)
    point = UUID(bytes=hashlib.sha256(name.encode()).digest()[:16])
    payload = _get(f"/collections/socraticode_metadata/points/{point}")["result"]["payload"]
    if (payload["collectionName"] != name or payload["projectPath"] != str(tools.root)
            or payload["indexingStatus"] != "completed"):
        raise ValueError("Index does not identify a completed snapshot of this project.")
    profile = json.loads(payload["effectiveIndexProfile"])
    embedding = profile["embedding"]
    if (profile["schemaVersion"] != 1 or profile["indexFormatVersion"] != 2
            or profile["kind"] != "code" or profile["source"] != "fresh"
            or profile["legacyUnverifiedFields"] != [] or embedding["provider"] != "lmstudio"
            or embedding["model"] != model or embedding["dimensions"] != dimensions):
        raise ValueError("Unsupported index profile.")
    hashes = json.loads(payload["fileHashes"])
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError("Missing file hashes.")
    return hashes


def check_status(text: str, root: Path) -> int:
    lines = text.splitlines()
    details = "\n".join(lines[4:]).casefold()
    if (lines[:3] != [f"Project: {root}", f"Collection: {collection(root)}", "Status: green"]
            or "File watcher: disabled (SOCRATICODE_WATCHER=off)" not in lines
            or any(marker in details for marker in
                   ("warning:", "index profile:", "in progress", "incomplete", "actively indexing", "failed"))):
        raise ValueError("Unverified snapshot.")
    chunks = lines[3].removeprefix("Indexed chunks: ")
    if chunks == lines[3] or not chunks.isdecimal() or int(chunks) < 1:
        raise ValueError("Empty snapshot.")
    return int(chunks)
