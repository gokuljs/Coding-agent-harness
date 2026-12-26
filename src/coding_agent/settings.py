"""Private, endpoint-bound user settings with legacy checkout and shell overrides."""

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


CHECKOUT = Path(__file__).resolve().parents[2]
KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "google": "GOOGLE_API_KEY",
    "modal": "MODAL_PROXY_TOKEN",
    "self-hosted": "CODING_AGENT_API_KEY",
}
_FIELDS = {
    "provider": "CODING_AGENT_PROVIDER", "model": "CODING_AGENT_MODEL",
    "endpoint": "CODING_AGENT_BASE_URL", "region": "MODAL_REGION", "execution": "CIPHER_EXECUTION",
    "logfire_token": "LOGFIRE_TOKEN",
}
_MAX_SIZE = 1_048_576


def _folder(workspace: Path | None) -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    folder = base / "cipher"
    if not folder.is_absolute() or folder.is_symlink():
        raise ValueError("Use an absolute private configuration directory without symlinks.")
    folder = folder.resolve()
    if (folder.is_relative_to(CHECKOUT.resolve()) or (workspace and folder.is_relative_to(workspace.resolve()))
            or any((parent / ".git").exists() for parent in (folder, *folder.parents))):
        raise ValueError("Keep Cipher settings outside repositories and the selected workspace.")
    return folder


def config_dir(workspace: Path | None = None) -> Path:
    """Return an owner-only directory suitable for personal Cipher configuration."""
    folder = _folder(workspace)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Keep the Cipher configuration directory private (mode 0700).")
    return folder


def _check_profile_file(info: os.stat_result) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_nlink != 1 or info.st_size > _MAX_SIZE):
        raise ValueError("Keep settings.json private to your account (mode 0600).")


def read_profile(workspace: Path | None = None) -> dict:
    folder = _folder(workspace)
    path = folder / "settings.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        config_dir(workspace)
        _check_profile_file(os.fstat(fd))
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Unrecognized Cipher settings format.")
    return data


@contextmanager
def _profile_lock(workspace: Path | None):
    folder = config_dir(workspace)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield folder, fd
    finally:
        os.close(fd)


def reset_profile(workspace: Path) -> None:
    """Remove only the active settings file, without loading or backing up its secrets."""
    with _profile_lock(workspace) as (_, fd):
        try:
            info = os.stat("settings.json", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        _check_profile_file(info)
        os.unlink("settings.json", dir_fd=fd)


def save_profile(changes: dict, *, credential: tuple[str, str] | None = None,
                 workspace: Path | None = None) -> None:
    """Lock across read and replace so independent AWS and model changes both survive."""
    with _profile_lock(workspace) as (folder, _):
        data = {**read_profile(workspace), **changes, "version": 1}
        if credential is not None:
            name, value = credential
            data.setdefault("credentials", {})[name] = value
        raw = json.dumps(data, allow_nan=False).encode()
        if len(raw) > _MAX_SIZE:
            raise ValueError("Cipher settings exceed the size limit.")
        with NamedTemporaryFile(dir=folder, delete=False) as stream:
            try:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(stream.name, folder / "settings.json")
            finally:
                Path(stream.name).unlink(missing_ok=True)


def save_preferences(*, execution: str, workspace: Path | None = None) -> None:
    if execution not in ("local", "microvm"):
        raise ValueError("Choose Local or AWS.")
    save_profile({"execution": execution}, workspace=workspace)


def destination(provider: str, endpoint: str = "", region: str = "") -> str:
    if provider == "self-hosted":
        return f"{provider}:{endpoint.rstrip('/')}"
    if provider == "modal":
        return f"{provider}:{region}"
    return provider


def _legacy() -> dict[str, str]:
    from dotenv import dotenv_values

    # A checkout cannot grant trace export, guest access, trust or network permissions.
    return {
        name: value
        for name, value in dotenv_values(CHECKOUT / ".env", interpolate=False).items()
        if value is not None and name not in {"CIPHER_EXECUTION", "CIPHER_AGENT_MODELS", "CIPHER_RESEARCH_HOSTS"}
        and not name.startswith(("LOGFIRE_", "AWS_"))
        and (not name.startswith("CIPHER_MICROVM_")
             or name in {"CIPHER_MICROVM_HOURLY_USD", "CIPHER_MICROVM_LAUNCH_USD"})
    }


def credential_for(profile: dict, provider: str, endpoint: str = "", region: str = "",
                   *, legacy: dict | None = None) -> str:
    """Never combine a key from one source with a different endpoint from another."""
    key = KEYS[provider]
    target = destination(provider, endpoint, region)
    legacy = _legacy() if legacy is None else legacy
    saved = profile.get("credentials", {})
    for source in (os.environ, legacy):
        if source is legacy and target in saved:
            return saved[target]
        origin = destination(provider, source.get("CODING_AGENT_BASE_URL", ""), source.get("MODAL_REGION", "us-west"))
        if target != origin:
            continue
        if key in source:
            return source[key].strip()
        if provider == "google" and source.get("GEMINI_API_KEY"):
            return source["GEMINI_API_KEY"].strip()
        if provider == "modal" and source.get("MODAL_PROXY_TOKEN_ID") and source.get("MODAL_PROXY_TOKEN_SECRET"):
            return f"{source['MODAL_PROXY_TOKEN_ID']}.{source['MODAL_PROXY_TOKEN_SECRET']}"
    return ""


def load_settings() -> dict[str, str]:
    profile = read_profile()
    legacy = _legacy()
    private = {key: profile[name] for name, key in _FIELDS.items() if name in profile}
    settings = {**legacy, **private, **os.environ}
    for provider, key in KEYS.items():
        value = credential_for(profile, provider, settings.get("CODING_AGENT_BASE_URL", ""),
                               settings.get("MODAL_REGION", "us-west"), legacy=legacy)
        if value:
            settings[key] = value
        else:
            settings.pop(key, None)
    if profile.get("tracing") is False:
        settings["LOGFIRE_SEND_TO_LOGFIRE"] = "false"
    return settings
