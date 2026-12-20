"""Package the local runner as a deterministic AWS MicroVM build artifact."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo


PROFILES = {
    "cipher-base": (),
    "cipher-python": ("python",),
    "cipher-web": ("web",),
    "cipher-go": ("go",),
    "cipher-rust": ("rust",),
    "cipher-fullstack": ("python", "web", "go", "rust"),
}


def package(output: Path, profile: str = "cipher-base") -> None:
    layers = PROFILES[profile]
    repo = Path(__file__).resolve().parent.parent
    files = {
        "Dockerfile": repo / "sandbox" / "Dockerfile",
        "coding_agent/__init__.py": repo / "src" / "coding_agent" / "__init__.py",
        "coding_agent/destructive.py": repo / "src" / "coding_agent" / "destructive.py",
        "coding_agent/feedback/permissions.py": repo / "src" / "coding_agent" / "feedback" / "permissions.py",
        "coding_agent/microvm_runner.py": repo / "src" / "coding_agent" / "microvm_runner.py",
        "coding_agent/microvm_image.py": repo / "src" / "coding_agent" / "microvm_image.py",
        "coding_agent/microvm_workspace.py": repo / "src" / "coding_agent" / "microvm_workspace.py",
        "coding_agent/tools.py": repo / "src" / "coding_agent" / "tools.py",
    }
    for module in ("isolation", "download", "registry", "policy", "patch"):
        name = f"coding_agent/microvm_{module}.py"
        files[name] = repo / "src" / name
    for module in (
        "configuration",
        "execution/__init__", "execution/processes", "execution/guest",
        "providers/runtime", "providers/http", "providers/destinations", "providers/browser_probe", "providers/browser", "providers/terminal",
    ):
        name = f"coding_agent/feedback/{module}.py"
        files[name] = repo / "src" / name
    contents = {name: path.read_bytes() for name, path in files.items()}
    contents.setdefault("coding_agent/feedback/__init__.py", b"")
    contents["coding_agent/feedback/providers/__init__.py"] = b""
    contents["coding_agent/image.json"] = json.dumps({"profile": profile, "layers": layers}).encode()
    additions = [repo / "sandbox" / "profiles" / f"{name}.Dockerfile" for name in layers]
    instructions = b"\n".join(path.read_bytes() for path in additions)
    contents["Dockerfile"] = contents["Dockerfile"].replace(b"# PROFILE_LAYERS", instructions)
    with ZipFile(output, mode="w", compression=ZIP_STORED) as archive:
        for name, content in sorted(contents.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path for the local ZIP file")
    parser.add_argument("--profile", choices=PROFILES, default="cipher-base")
    args = parser.parse_args()
    package(args.output, args.profile)
    print(f"{args.output}: sha256 {hashlib.sha256(args.output.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    main()
