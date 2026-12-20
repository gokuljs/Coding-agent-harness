"""Discover specialist roles once, outside any agent's working copy."""

import os
import pwd
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .microvm_workspace import open_parent, read_entry


@dataclass(frozen=True)
class Role:
    name: str
    description: str
    tools: frozenset[str]
    children: frozenset[str]
    instructions: str = ""
    model: str | None = None
    writer: bool = False


_READ = frozenset({"read", "grep", "glob", "lookup_skills", "activate_skill", "skill_resource", "read_memory"})
_WRITE = frozenset({"write", "edit", "delete", "bash", "command_output", "code_intelligence"})
_TOOLS = _READ | _WRITE | {"delegate", "fetch_source"}
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_MAX_BYTES = 64 * 1024


def _builtin(name, description, *children, writer=False):
    tools = _READ
    if name == "debugger":
        tools |= {"bash", "command_output"}
    elif writer:
        tools |= _WRITE
    if children:
        tools |= {"delegate"}
    if name == "researcher":
        tools |= {"fetch_source"}
    return Role(name, description, tools, frozenset(children), writer=writer)


BUILTINS = (
    _builtin("explorer", "Locate relevant code and explain how it works."),
    _builtin("planner", "Plan the work and identify dependencies.", "explorer", "researcher"),
    _builtin("implementer", "Make and verify code changes.", "explorer", "debugger", "test-engineer", writer=True),
    _builtin("debugger", "Reproduce failures in a disposable copy and identify causes.", "explorer", "researcher",
             writer=True),
    _builtin("reviewer", "Report defects and missing test coverage.", "explorer", "test-engineer"),
    _builtin("researcher", "Check repository and approved public sources. Cite the evidence."),
    _builtin("test-engineer", "Write and run tests.", writer=True),
    _builtin("dependency-manager", "Check compatibility and update dependencies and lockfiles.", writer=True),
    _builtin("integration-agent", "Resolve conflicting changes for supervisor review.", "explorer", "debugger",
             writer=True),
)


def _home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _names(data: dict, key: str) -> frozenset[str]:
    values = data.get(key, [])
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise ValueError(f"Expected an array of {key}.")
    return frozenset(values)


def _parse(name: str, raw: bytes, approved_models: frozenset[str]) -> Role:
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError(f"Invalid TOML for role {name}.") from None
    if data.keys() - {"name", "description", "tools", "children", "instructions", "model", "writer"}:
        raise ValueError(f"Unknown setting in role {name}.")
    if data.get("name", name) != name:
        raise ValueError(f"Role name must match {name}.toml.")
    description = data.get("description")
    instructions = data.get("instructions", "")
    if (not isinstance(description, str) or not description.strip() or len(description) > 1024
            or not description.isprintable() or not isinstance(instructions, str)):
        raise ValueError(f"Invalid description or instructions for role {name}.")
    model = data.get("model")
    if model is not None and (not isinstance(model, str) or model not in approved_models):
        raise ValueError(f"Unapproved model for role {name}.")
    tools = _names(data, "tools") if "tools" in data else _READ
    children = _names(data, "children")
    if children and "tools" not in data:
        tools |= {"delegate"}
    if ("delegate" in tools) != bool(children):
        raise ValueError(f"Role {name} must pair delegate with permitted children.")
    if not tools <= _TOOLS:
        raise ValueError(f"Invalid tools for role {name}.")
    writer = data.get("writer", bool(tools & _WRITE))
    if type(writer) is not bool or (not writer and tools & _WRITE):
        raise ValueError(f"Invalid writer permission for role {name}.")
    return Role(name, description, tools, children, instructions, model, writer)


def _load(catalog: dict[str, Role], base: Path, path: Path, approved_models: frozenset[str]) -> None:
    try:
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with open_parent(fd, (*path.parts, "")) as directory:
                for filename in sorted(os.listdir(directory)):
                    if not filename.endswith(".toml"):
                        continue
                    name = filename.removesuffix(".toml")
                    if len(name) > 64 or not _NAME.fullmatch(name):
                        raise ValueError("Role filenames must use lowercase letters, digits and hyphens.")
                    if name in catalog:
                        raise ValueError(f"Duplicate or reserved role name {name}.")
                    entry = read_entry(directory, filename, limit=_MAX_BYTES)
                    if entry is None or entry.kind != "file":
                        raise ValueError(f"Expected a regular role file for {name}.")
                    catalog[name] = _parse(name, entry.data, approved_models)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return
    except OSError:
        raise ValueError(f"Cannot read role definitions in {path}.") from None


def load_roles(root: Path, approved_models: frozenset[str] = frozenset()) -> dict[str, Role]:
    """Reject collisions across sources. A project cannot shadow an existing role."""
    catalog = {role.name: role for role in BUILTINS}
    root = root.resolve(strict=True)
    home = _home()
    personal = Path(".config/cipher/roles")
    if not (home / personal).is_relative_to(root):
        _load(catalog, home, personal, approved_models)
    _load(catalog, root, Path(".cipher/roles"), approved_models)
    for role in catalog.values():
        if not role.children <= catalog.keys() or "integration-agent" in role.children:
            raise ValueError(f"Unknown or reserved child role in {role.name}.")
    return catalog
