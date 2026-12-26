"""Configuration, path discovery, and privacy boundary rules for wechat-cli."""

from __future__ import annotations

import json
import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_DB_DIR = Path("~/.local/share/wechat-mcp/decrypted")
DEFAULT_CONFIG_PATH = Path("~/.config/wechat-cli/config.json")

MODEL_SEARCH_DIRS = (
    Path("~/.config/wechat-cli/models"),
    Path("~/.local/share/wechat-cli/models"),
    Path("~/.local/share/wechat-mcp/models"),
    Path("~/.cache/whisper"),
    Path("/opt/homebrew/share/whisper.cpp"),
    Path("/usr/local/share/whisper.cpp"),
)

WHISPER_BIN_CANDIDATES = (
    "whisper-cli",
    "whisper-cpp",
    "/opt/homebrew/bin/whisper-cli",
    "/usr/local/bin/whisper-cli",
)


@dataclass(frozen=True)
class PrivacyConfig:
    """User-local privacy boundaries loaded from ~/.config/wechat-cli/config.json."""

    excluded_chats: frozenset[str] = field(default_factory=frozenset)
    todo_only_chats: frozenset[str] = field(default_factory=frozenset)

    def is_excluded(self, *identifiers: str | None) -> bool:
        """Return True if any non-empty identifier matches excluded_chats."""
        if not self.excluded_chats:
            return False
        return any(ident and ident in self.excluded_chats for ident in identifiers)

    def is_todo_only(self, *identifiers: str | None) -> bool:
        """Return True if any non-empty identifier matches todo_only_chats."""
        if not self.todo_only_chats:
            return False
        return any(ident and ident in self.todo_only_chats for ident in identifiers)

    def boundary_for(self, *identifiers: str | None) -> str | None:
        """Return 'excluded', 'todo_only', or None for the given identifiers."""
        if self.is_excluded(*identifiers):
            return "excluded"
        if self.is_todo_only(*identifiers):
            return "todo_only"
        return None


@dataclass(frozen=True)
class AppConfig:
    """Resolved runtime configuration for wechat-cli."""

    db_dir: Path
    config_path: Path
    config_exists: bool
    config_mode_ok: bool
    config_mode_octal: str | None
    whisper_bin: Path | None
    whisper_model: Path | None
    privacy: PrivacyConfig
    warnings: tuple[str, ...] = ()


def _coerce_str_set(raw: Any) -> frozenset[str]:
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(str(item).strip() for item in raw if str(item).strip())


def discover_whisper_bin(explicit: str | None = None) -> Path | None:
    """Locate a local whisper.cpp CLI binary if installed."""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    env_bin = os.environ.get("WECHAT_CLI_WHISPER_BIN")
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(WHISPER_BIN_CANDIDATES)

    for candidate in candidates:
        expanded = Path(candidate).expanduser()
        if expanded.is_file() and os.access(expanded, os.X_OK):
            return expanded
        found = shutil.which(candidate)
        if found:
            return Path(found)
    return None


def discover_whisper_model(explicit: str | None = None) -> Path | None:
    """Locate a local ggml whisper model binary if available."""
    for raw in (explicit, os.environ.get("WECHAT_CLI_WHISPER_MODEL")):
        if raw:
            p = Path(raw).expanduser()
            if p.is_file():
                return p

    preferred_names = (
        "ggml-base.bin",
        "ggml-small.bin",
        "ggml-medium.bin",
        "ggml-large-v3-turbo.bin",
        "ggml-tiny.bin",
    )
    for base_dir in MODEL_SEARCH_DIRS:
        expanded = base_dir.expanduser()
        if not expanded.is_dir():
            continue
        for name in preferred_names:
            candidate = expanded / name
            if candidate.is_file():
                return candidate
        for candidate in sorted(expanded.glob("ggml-*.bin")):
            if candidate.is_file():
                return candidate
    return None


def load_config(
    db_dir_override: str | None = None,
    config_path_override: str | None = None,
    whisper_bin_override: str | None = None,
    whisper_model_override: str | None = None,
) -> AppConfig:
    """Load configuration from CLI overrides, environment variables, and JSON file."""
    raw_cfg_path = (
        config_path_override
        or os.environ.get("WECHAT_CLI_CONFIG")
        or str(DEFAULT_CONFIG_PATH)
    )
    config_path = Path(raw_cfg_path).expanduser()

    data: dict[str, Any] = {}
    warnings: list[str] = []
    config_exists = config_path.is_file()
    config_mode_ok = True
    config_mode_octal: str | None = None

    if config_exists:
        try:
            mode = stat.S_IMODE(config_path.stat().st_mode)
            config_mode_octal = f"0o{mode:03o}"
            if mode & 0o077:
                config_mode_ok = False
                warnings.append(
                    f"Config file permissions are {config_mode_octal}; recommend chmod 600 {config_path}"
                )
        except OSError as exc:
            warnings.append(f"Unable to stat config file: {exc}")

        try:
            parsed = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
            else:
                warnings.append("Config JSON root must be an object; ignoring file.")
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"Failed to load config file {config_path}: {exc}")

    raw_db_dir = (
        db_dir_override
        or os.environ.get("WECHAT_CLI_DB_DIR")
        or (str(data["db_dir"]) if data.get("db_dir") else None)
        or str(DEFAULT_DB_DIR)
    )
    db_dir = Path(raw_db_dir).expanduser()

    privacy = PrivacyConfig(
        excluded_chats=_coerce_str_set(data.get("excluded_chats")),
        todo_only_chats=_coerce_str_set(data.get("todo_only_chats")),
    )

    whisper_bin = discover_whisper_bin(
        whisper_bin_override or (str(data["whisper_bin"]) if data.get("whisper_bin") else None)
    )
    whisper_model = discover_whisper_model(
        whisper_model_override
        or (str(data["whisper_model"]) if data.get("whisper_model") else None)
    )

    return AppConfig(
        db_dir=db_dir,
        config_path=config_path,
        config_exists=config_exists,
        config_mode_ok=config_mode_ok,
        config_mode_octal=config_mode_octal,
        whisper_bin=whisper_bin,
        whisper_model=whisper_model,
        privacy=privacy,
        warnings=tuple(warnings),
    )


def write_default_config(config_path: Path | None = None, overwrite: bool = False) -> Path:
    """Create a starter config.json with 0600 permissions."""
    target = (config_path or DEFAULT_CONFIG_PATH).expanduser()
    if target.exists() and not overwrite:
        raise FileExistsError(f"Config already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    template = {
        "db_dir": "~/.local/share/wechat-mcp/decrypted",
        "excluded_chats": [],
        "todo_only_chats": [],
    }
    payload = json.dumps(template, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(target, 0o600)
    return target
