"""Tests for configuration loading, 0600 permissions, and privacy boundary rules."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from wechat_cli.config import load_config, write_default_config


def test_write_default_config_sets_0600(tmp_path: Path) -> None:
    cfg = tmp_path / "wechat-cli" / "config.json"
    created = write_default_config(cfg)
    assert created == cfg
    mode = stat.S_IMODE(cfg.stat().st_mode)
    assert mode == 0o600
    loaded = load_config(config_path_override=str(cfg))
    assert loaded.config_exists is True
    assert loaded.config_mode_ok is True


def test_world_readable_config_emits_warning(tmp_path: Path) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"excluded_chats": ["user_x"], "todo_only_chats": ["user_y"]}), encoding="utf-8")
    os.chmod(cfg, 0o644)
    loaded = load_config(config_path_override=str(cfg))
    assert loaded.config_mode_ok is False
    assert any("chmod 600" in w for w in loaded.warnings)
    assert loaded.privacy.is_excluded("user_x") is True
    assert loaded.privacy.is_todo_only("user_y") is True
    assert loaded.privacy.boundary_for("user_x") == "excluded"
    assert loaded.privacy.boundary_for("user_y") == "todo_only"
    assert loaded.privacy.boundary_for("user_z") is None


def test_db_dir_precedence(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"db_dir": str(tmp_path / "from_cfg")}), encoding="utf-8")
    os.chmod(cfg, 0o600)

    monkeypatch.setenv("WECHAT_CLI_DB_DIR", str(tmp_path / "from_env"))
    c1 = load_config(config_path_override=str(cfg))
    assert c1.db_dir == tmp_path / "from_env"

    c2 = load_config(db_dir_override=str(tmp_path / "from_cli"), config_path_override=str(cfg))
    assert c2.db_dir == tmp_path / "from_cli"
