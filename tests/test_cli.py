"""End-to-end CLI tests for all wechat-cli subcommands (human and --json outputs)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

from wechat_cli.cli import main


def _run_json(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def test_doctor_command(capsys, synthetic_db_dir: Path, privacy_config_file: Path) -> None:
    code, data = _run_json(
        capsys,
        ["doctor", "--db-dir", str(synthetic_db_dir), "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert data["ok"] is True
    assert len(data["databases"]["message_shards"]) == 1
    assert data["databases"]["contact.db"]["readable"] is True
    assert data["privacy"]["excluded_count"] == 1
    assert data["privacy"]["todo_only_count"] == 1

    # Human output smoke test
    assert main(["doctor", "--db-dir", str(synthetic_db_dir), "--config", str(privacy_config_file)]) == 0
    human = capsys.readouterr().out
    assert "wechat-cli doctor [OK]" in human
    assert "user_private" not in human  # Never expose actual excluded IDs


def test_chats_command_filters_and_privacy(capsys, privacy_config_file: Path) -> None:
    code, data = _run_json(capsys, ["chats", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    usernames = [c["username"] for c in data["chats"]]
    assert "user_private" not in usernames
    assert "user_hidden" not in usernames
    assert "user_alice" in usernames
    assert "room_study_001@chatroom" in usernames

    todo_item = next(c for c in data["chats"] if c["username"] == "user_todo_only")
    assert todo_item["privacy_boundary"] == "todo_only"
    assert "privacy_notice" in todo_item

    # Group filter
    code, gdata = _run_json(
        capsys, ["chats", "--config", str(privacy_config_file), "--type", "group", "--json"]
    )
    assert code == 0
    assert [c["username"] for c in gdata["chats"]] == ["room_study_001@chatroom"]


def test_messages_rich_expansion_and_privacy_block(capsys, privacy_config_file: Path) -> None:
    code, data = _run_json(
        capsys, ["messages", "Alice", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert data["chat"] == "user_alice"
    kinds = [m["kind"] for m in data["messages"]]
    assert kinds == [
        "text",
        "link",
        "file",
        "quote",
        "transfer",
        "redpacket",
        "miniprogram",
        "location",
        "merge_forward",
        "voice",
    ]
    voice_msg = data["messages"][-1]
    assert voice_msg["extra"]["cached_transcript"] == "明天九点楼下见"

    # Excluded chat must be blocked with exit code 2
    code, err = _run_json(
        capsys, ["messages", "user_private", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 2
    assert err["error"] == "privacy_blocked"

    # Todo-only chat carries notice
    code, todo = _run_json(
        capsys, ["messages", "user_todo_only", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert todo["privacy_boundary"] == "todo_only"


def test_search_cross_shard_including_zstd_and_biz(capsys, privacy_config_file: Path) -> None:
    # Search inside zstd-compressed biz card
    code, data = _run_json(
        capsys, ["search", "Campus Cafe", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert data["count"] >= 2
    assert all(r["source"] == "biz" for r in data["results"])

    # Search with --no-biz excludes biz shards
    code, nobiz = _run_json(
        capsys, ["search", "Campus Cafe", "--no-biz", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert nobiz["count"] == 0

    # Excluded chat content must never leak in search
    code, leak = _run_json(
        capsys, ["search", "UniqueSecretToken999", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert leak["count"] == 0

    # Search inside cached voice transcript
    code, vhit = _run_json(
        capsys, ["search", "楼下见", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert vhit["count"] == 1
    assert vhit["results"][0]["kind"] == "voice"


def test_pay_and_biz_commands(capsys, privacy_config_file: Path) -> None:
    code, pay = _run_json(capsys, ["pay", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    assert pay["count"] == 3
    assert pay["summary"]["expense_total"] == 42.5
    assert pay["summary"]["refund_total"] == 12.5
    assert pay["summary"]["income_total"] == 100.0
    assert pay["summary"]["net_expense"] == 30.0

    # Merchant filter
    code, filtered = _run_json(
        capsys, ["pay", "--merchant", "Campus", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert filtered["count"] == 2

    # Biz command excluding pay
    code, biz = _run_json(
        capsys, ["biz", "--exclude-pay", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert biz["count"] == 1
    assert biz["records"][0]["fields"]["实例名称"] == "demo-vps-sg"


def test_moments_and_interactions(capsys, privacy_config_file: Path) -> None:
    code, data = _run_json(capsys, ["moments", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    assert data["count"] == 1  # user_private excluded
    m = data["moments"][0]
    assert m["text"] == "Great hiking day!"
    assert m["location"]["poi_name"] == "Fragrant Hills"
    assert m["link"]["title"] == "Trail Map"
    assert m["finder"]["nickname"] == "OutdoorLab"

    code, inter = _run_json(
        capsys,
        ["moments", "--interactions", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert inter["count"] == 2  # user_private excluded
    kinds = {i["kind"] for i in inter["interactions"]}
    assert kinds == {"like", "comment"}


def test_solitaires_and_friend_requests(capsys, privacy_config_file: Path) -> None:
    code, sol = _run_json(capsys, ["solitaires", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    assert sol["count"] == 1
    assert sol["solitaires"][0]["chat_name"] == "Study Group"
    assert sol["solitaires"][0]["entries"] == ["1. Alice", "2. Bob"]

    code, fr = _run_json(
        capsys, ["friend-requests", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    assert fr["count"] == 2
    incoming = [r for r in fr["requests"] if r["direction"] == "incoming"]
    assert len(incoming) == 1
    assert incoming[0]["scene_label"] == "通过群聊"
    assert incoming[0]["history"][0]["text"] == "Hi, I am from the study group"


def test_voice_list_extract_and_transcribe(
    capsys, privacy_config_file: Path, tmp_path: Path
) -> None:
    code, vlist = _run_json(capsys, ["voice", "list", "--config", str(privacy_config_file), "--json"])
    assert code == 0
    # user_private voice (3002) must be excluded
    assert vlist["count"] == 2
    ids = {v["voice_id"] for v in vlist["voices"]}
    assert ids == {1010, 1011}

    # Raw extract
    out_raw = tmp_path / "clip.opusraw"
    code, ext = _run_json(
        capsys,
        ["voice", "extract", "1010", "-o", str(out_raw), "--raw", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert out_raw.read_bytes().startswith(b"#!OPUS_RAW_V1")

    # Transcribe uses cached transcript first
    code, tr = _run_json(
        capsys,
        ["voice", "transcribe", "1010", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 0
    assert tr["source"] == "wechat_cache"
    assert tr["transcript"] == "明天九点楼下见"

    # Transcribe with --force calls whisper pipeline
    with mock.patch(
        "wechat_cli.queries.transcribe_voice_blob",
        return_value={"format": "opus_raw_v1", "transcript": "强制离线转写结果"},
    ):
        code, forced = _run_json(
            capsys,
            ["voice", "transcribe", "1010", "--force", "--config", str(privacy_config_file), "--json"],
        )
    assert code == 0
    assert forced["source"] == "whisper.cpp"
    assert forced["transcript"] == "强制离线转写结果"

    # Excluded chat voice blocked with code 2
    code, blk = _run_json(
        capsys,
        ["voice", "transcribe", "3002", "--config", str(privacy_config_file), "--json"],
    )
    assert code == 2
    assert blk["error"] == "privacy_blocked"
