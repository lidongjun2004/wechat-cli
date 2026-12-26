"""Tests for P0+P1 CLI features: unread, context, FTS5 multi-word search, disambiguation, favorites, media."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from test_crypto_sync import encrypt_v4_dat

from wechat_cli.cli import main
from wechat_cli.db import md5_hex


def _run_json(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_unread_aggregation_and_privacy(capsys, privacy_config_file: Path) -> None:
    code, data = _run_json(
        capsys,
        ["unread", "--messages-per-chat", "3", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    users = [c["username"] for c in data["chats"]]
    assert "user_private" not in users
    assert "user_alice" in users
    assert "room_study_001@chatroom" in users
    todo = next(c for c in data["chats"] if c["username"] == "user_todo_only")
    assert todo["privacy_boundary"] == "todo_only"
    assert len(todo["messages"]) == 1

    # --no-groups filters out chatrooms
    code, dm_only = _run_json(
        capsys,
        ["unread", "--no-groups", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert all(c["chat_type"] != "group" for c in dm_only["chats"])


def test_context_by_server_id_and_timestamp(capsys, privacy_config_file: Path) -> None:
    code, ctx = _run_json(
        capsys,
        [
            "context",
            "user_alice",
            "--server-id",
            "1004",
            "--before",
            "2",
            "--after",
            "2",
            "--config",
            str(privacy_config_file),
            "--json",
        ],
    )
    assert code == 0
    assert ctx["count"] == 5
    anchors = [m for m in ctx["messages"] if m["is_anchor"]]
    assert len(anchors) == 1
    assert anchors[0]["server_id"] == 1004

    # Timestamp anchor
    code, tctx = _run_json(
        capsys,
        [
            "context",
            "user_alice",
            "--timestamp",
            "1735200040",
            "--before",
            "1",
            "--after",
            "1",
            "--config",
            str(privacy_config_file),
            "--json",
        ],
    )
    assert code == 0
    assert tctx["anchor_local_id"] == 5
    assert tctx["count"] == 3


def test_fts5_multi_word_and_search(capsys, privacy_config_file: Path) -> None:
    # Multi-word AND across FTS5 shadow table
    code, res = _run_json(
        capsys,
        ["search", "calculus slides", "--no-biz", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert res["engine"] == "fts5_shadow"
    assert res["count"] == 1
    assert res["results"][0]["chat"] == "room_study_001@chatroom"

    # Non-matching second word returns 0
    code, empty = _run_json(
        capsys,
        ["search", "calculus nonexistent", "--no-biz", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert empty["count"] == 0

    # Excluded chat never leaks via FTS5 shadow table
    code, leak = _run_json(
        capsys,
        ["search", "UniqueSecretToken999", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert leak["count"] == 0


def test_ambiguous_chat_returns_candidates(
    capsys, synthetic_db_dir: Path, privacy_config_file: Path
) -> None:
    # Add a second contact sharing substring "Alice" with a message table
    with sqlite3.connect(synthetic_db_dir / "contact" / "contact.db") as conn:
        conn.execute(
            "INSERT INTO contact VALUES (99, 'user_alice_2', 1, '', '', 0, 0, 0, 'Alice Second', 'Alice2')"
        )
    with sqlite3.connect(synthetic_db_dir / "message" / "message_0.db") as conn:
        tname = f"Msg_{md5_hex('user_alice_2')}"
        conn.execute(
            f"CREATE TABLE {tname} (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, sort_seq INTEGER, real_sender_id INTEGER, create_time INTEGER, status INTEGER, upload_status INTEGER, download_status INTEGER, server_seq INTEGER, origin_source INTEGER, source TEXT, message_content TEXT, compress_content TEXT, packed_info_data BLOB, WCDB_CT_message_content INTEGER, WCDB_CT_source INTEGER)"
        )
        conn.execute(f"INSERT INTO {tname} VALUES (1, 9999, 1, 1, 1, 1735200010, 0, 0, 0, 0, 0, '', 'Hi', '', NULL, 0, 0)")

    code, err = _run_json(
        capsys,
        ["messages", "Alice", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 3
    assert err["error"] == "ambiguous_chat"
    assert len(err["candidates"]) == 2


def test_favorites_and_privacy(capsys, privacy_config_file: Path) -> None:
    code, fav = _run_json(capsys, ["favorites", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    # Secret Fav from user_private must be excluded
    assert fav["count"] == 2
    assert all(item["from_user"] != "user_private" for item in fav["favorites"])

    # Filter by tag and keyword
    code, tagged = _run_json(
        capsys,
        ["favorites", "--tag", "algorithms", "-q", "Graph", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert tagged["count"] == 1
    assert tagged["favorites"][0]["url"] == "https://example.com/graph"


def test_media_files_images_and_v4_dat_export(
    capsys, synthetic_db_dir: Path, privacy_config_file: Path, tmp_path: Path
) -> None:
    # Prepare synthetic account_dir containing msg/file and msg/attach with encrypted V4 .dat
    acct_dir = tmp_path / "wechat_acct"
    (acct_dir / "db_storage").mkdir(parents=True)
    file_dir = acct_dir / "msg" / "file" / "2026-12"
    file_dir.mkdir(parents=True)
    (file_dir / "lecture_notes.pdf").write_bytes(b"%PDF-1.7 demo")

    aes_key_str = "demoaeskey123456"
    xor_key = 0x5A
    fake_jpeg = b"\xff\xd8\xff\xe0" + (b"B" * 1200) + b"\xff\xd9"
    dat_bytes = encrypt_v4_dat(fake_jpeg, aes_key_str.encode("ascii"), xor_key)

    alice_img_dir = acct_dir / "msg" / "attach" / md5_hex("user_alice") / "2026-12" / "Img"
    alice_img_dir.mkdir(parents=True)
    (alice_img_dir / "sample_photo.dat").write_bytes(dat_bytes)

    priv_img_dir = acct_dir / "msg" / "attach" / md5_hex("user_private") / "2026-12" / "Img"
    priv_img_dir.mkdir(parents=True)
    (priv_img_dir / "private_photo.dat").write_bytes(dat_bytes)

    keys_file = tmp_path / "keys.json"
    keys_file.write_text(
        json.dumps({"_image_aes_key": aes_key_str, "_image_xor_key": xor_key}),
        encoding="utf-8",
    )
    os.chmod(keys_file, 0o600)

    # media files
    code, mfiles = _run_json(
        capsys,
        [
            "media",
            "files",
            "--ext",
            "pdf",
            "--config",
            str(privacy_config_file),
            "--source-dir",
            str(acct_dir / "db_storage"),
            "--json",
        ],
    )
    assert code == 0
    assert mfiles["count"] == 1
    assert mfiles["files"][0]["exists"] is True

    # media images (must exclude user_private)
    code, mimgs = _run_json(
        capsys,
        [
            "media",
            "images",
            "--config",
            str(privacy_config_file),
            "--source-dir",
            str(acct_dir / "db_storage"),
            "--json",
        ],
    )
    assert code == 0
    assert mimgs["count"] == 1
    assert mimgs["images"][0]["rowid"] == 10

    # Export and decrypt V4 .dat image
    out_img = tmp_path / "exported.jpg"
    code, exp = _run_json(
        capsys,
        [
            "media",
            "export",
            "10",
            "-o",
            str(out_img),
            "--config",
            str(privacy_config_file),
            "--source-dir",
            str(acct_dir / "db_storage"),
            "--keys-file",
            str(keys_file),
            "--json",
        ],
    )
    assert code == 0
    assert exp["cipher"] == "v4_aes_xor"
    assert exp["extension"] == ".jpg"
    assert out_img.read_bytes() == fake_jpeg

    # Attempting to export excluded chat's image must be blocked (exit code 2)
    code, blk = _run_json(
        capsys,
        [
            "media",
            "export",
            "11",
            "-o",
            str(tmp_path / "blocked.jpg"),
            "--config",
            str(privacy_config_file),
            "--source-dir",
            str(acct_dir / "db_storage"),
            "--keys-file",
            str(keys_file),
            "--json",
        ],
    )
    assert code == 2
    assert blk["error"] == "privacy_blocked"
