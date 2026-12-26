"""Command-line interface for wechat-cli."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config, write_default_config
from .db import WeChatStore
from .formatters import (
    format_biz,
    format_chats,
    format_doctor,
    format_friend_requests,
    format_json,
    format_messages,
    format_moments,
    format_moments_interactions,
    format_pay,
    format_search,
    format_solitaires,
    format_voice_list,
)
from .queries import (
    PrivacyBlockedError,
    QueryError,
    query_biz,
    query_chats,
    query_doctor,
    query_friend_requests,
    query_messages,
    query_moments,
    query_moments_interactions,
    query_pay,
    query_search,
    query_solitaires,
    query_voice_extract,
    query_voice_list,
    query_voice_transcribe,
)
from .voice import VoiceDecodeError


def _add_common_flags(parser: argparse.ArgumentParser, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--db-dir",
        default=d,
        help="Path to decrypted WeChat 4.x SQLite directory (env: WECHAT_CLI_DB_DIR)",
    )
    parser.add_argument(
        "--config",
        default=d,
        help="Path to config.json (default: ~/.config/wechat-cli/config.json)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-cli",
        description="Read-only CLI for local decrypted WeChat 4.x SQLite databases.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_flags(parser, suppress_defaults=False)

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # doctor
    p_doc = sub.add_parser("doctor", help="Check decrypted DB shards, voice tools, and privacy config")
    _add_common_flags(p_doc, suppress_defaults=True)
    p_doc.add_argument(
        "--init-config",
        action="store_true",
        help="Create a starter ~/.config/wechat-cli/config.json (0600) if missing",
    )

    # chats
    p_chats = sub.add_parser("chats", help="List recent chats and unread counts")
    _add_common_flags(p_chats, suppress_defaults=True)
    p_chats.add_argument("-q", "--query", help="Filter chats by remark, nickname, or username")
    p_chats.add_argument(
        "--type",
        dest="chat_type",
        choices=("all", "dm", "group", "biz"),
        default="all",
        help="Filter by chat type",
    )
    p_chats.add_argument("--unread-only", action="store_true", help="Only show chats with unread messages")
    p_chats.add_argument("--include-hidden", action="store_true", help="Include hidden sessions")
    p_chats.add_argument("-n", "--limit", type=int, default=30, help="Maximum chats to return (default: 30)")

    # messages
    p_msg = sub.add_parser("messages", help="Read messages from a chat with rich content expansion")
    _add_common_flags(p_msg, suppress_defaults=True)
    p_msg.add_argument("chat", help="Chat username, remark, nickname, or substring")
    p_msg.add_argument("--since", help="Start time (YYYY-MM-DD, ISO datetime, Unix ts, or 7d/24h/today)")
    p_msg.add_argument("--until", help="End time (YYYY-MM-DD, ISO datetime, Unix ts, or relative)")
    p_msg.add_argument("-n", "--limit", type=int, default=50, help="Maximum messages to return (default: 50)")
    p_msg.add_argument("--desc", action="store_true", help="Order newest messages first")

    # search
    p_search = sub.add_parser("search", help="Full-text search across message and biz_message shards")
    _add_common_flags(p_search, suppress_defaults=True)
    p_search.add_argument("query", help="Search keyword (case-insensitive substring)")
    p_search.add_argument("--chat", help="Restrict search to a single chat")
    p_search.add_argument("--since", help="Start time filter")
    p_search.add_argument("--until", help="End time filter")
    p_search.add_argument(
        "--include-biz",
        dest="include_biz",
        action="store_true",
        default=True,
        help="Include biz_message_*.db service/payment shards (default: enabled)",
    )
    p_search.add_argument(
        "--no-biz",
        dest="include_biz",
        action="store_false",
        help="Exclude biz_message_*.db shards",
    )
    p_search.add_argument("-n", "--limit", type=int, default=50, help="Maximum results (default: 50)")

    # pay
    p_pay = sub.add_parser("pay", help="Query structured WeChat Pay bills and summaries")
    _add_common_flags(p_pay, suppress_defaults=True)
    p_pay.add_argument("--merchant", help="Filter by merchant, payee, or item description")
    p_pay.add_argument("--since", help="Start time filter")
    p_pay.add_argument("--until", help="End time filter")
    p_pay.add_argument(
        "--direction",
        choices=("all", "expense", "income", "refund", "summary", "notice"),
        default="all",
        help="Filter by bill direction",
    )
    p_pay.add_argument("-n", "--limit", type=int, default=50, help="Maximum bills to return (default: 50)")

    # biz
    p_biz = sub.add_parser("biz", help="Query service/official account template cards and articles")
    _add_common_flags(p_biz, suppress_defaults=True)
    p_biz.add_argument("--account", help="Filter by service account username or display name")
    p_biz.add_argument("-q", "--query", help="Keyword filter on title/fields/articles")
    p_biz.add_argument("--since", help="Start time filter")
    p_biz.add_argument("--until", help="End time filter")
    p_biz.add_argument("--exclude-pay", action="store_true", help="Exclude WeChat Pay notifications")
    p_biz.add_argument("-n", "--limit", type=int, default=30, help="Maximum entries (default: 30)")

    # moments
    p_mom = sub.add_parser("moments", help="Read Moments timeline posts or likes/comments interactions")
    _add_common_flags(p_mom, suppress_defaults=True)
    p_mom.add_argument("--interactions", action="store_true", help="Read likes/comments from SnsMessage_tmp3")
    p_mom.add_argument("--user", help="Filter by contact username, remark, or nickname")
    p_mom.add_argument("-q", "--query", help="Keyword filter on Moment text, link title, or POI")
    p_mom.add_argument("--unread-only", action="store_true", help="Only unread interactions (with --interactions)")
    p_mom.add_argument("--since", help="Start time filter")
    p_mom.add_argument("--until", help="End time filter")
    p_mom.add_argument("-n", "--limit", type=int, default=20, help="Maximum items (default: 20)")

    # solitaires
    p_sol = sub.add_parser("solitaires", help="Read group solitaire check-in records")
    _add_common_flags(p_sol, suppress_defaults=True)
    p_sol.add_argument("--chat", help="Filter by group username or name")
    p_sol.add_argument("--since", help="Start time filter")
    p_sol.add_argument("--until", help="End time filter")
    p_sol.add_argument("-n", "--limit", type=int, default=30, help="Maximum records (default: 30)")

    # friend-requests
    p_fr = sub.add_parser("friend-requests", help="Read friend verification requests")
    _add_common_flags(p_fr, suppress_defaults=True)
    p_fr.add_argument(
        "--direction",
        choices=("all", "incoming", "outgoing"),
        default="all",
        help="Filter by incoming or outgoing requests",
    )
    p_fr.add_argument("--since", help="Start time filter")
    p_fr.add_argument("--until", help="End time filter")
    p_fr.add_argument("-n", "--limit", type=int, default=30, help="Maximum records (default: 30)")

    # voice
    p_voice = sub.add_parser("voice", help="List, extract, decode, and offline-transcribe voice messages")
    _add_common_flags(p_voice, suppress_defaults=True)
    p_voice.add_argument("--chat", help="Filter voice list by chat (when no sub-action is given)")
    p_voice.add_argument("--since", help="Start time filter")
    p_voice.add_argument("--until", help="End time filter")
    p_voice.add_argument("-n", "--limit", type=int, default=20, help="Maximum voice items (default: 20)")
    voice_sub = p_voice.add_subparsers(dest="voice_action", metavar="<action>")

    p_vl = voice_sub.add_parser("list", help="List voice blobs in media_*.db")
    _add_common_flags(p_vl, suppress_defaults=True)
    p_vl.add_argument("--chat", help="Filter by chat username or name")
    p_vl.add_argument("--since", help="Start time filter")
    p_vl.add_argument("--until", help="End time filter")
    p_vl.add_argument("-n", "--limit", type=int, default=20, help="Maximum items (default: 20)")

    p_ve = voice_sub.add_parser("extract", help="Extract and decode a voice blob to WAV (or --raw)")
    _add_common_flags(p_ve, suppress_defaults=True)
    p_ve.add_argument("voice_id", help="Voice server_id (svr_id) or local_id")
    p_ve.add_argument("-o", "--output", required=True, help="Output file path (.wav or raw)")
    p_ve.add_argument("--raw", action="store_true", help="Write original encoded voice blob without decoding")

    p_vt = voice_sub.add_parser("transcribe", help="Transcribe a voice message via cache or local whisper.cpp")
    _add_common_flags(p_vt, suppress_defaults=True)
    p_vt.add_argument("voice_id", help="Voice server_id (svr_id) or local_id")
    p_vt.add_argument("-l", "--language", default="zh", help="Whisper language code (default: zh)")
    p_vt.add_argument("--force", action="store_true", help="Ignore WeChat cached transcript and run whisper.cpp")
    p_vt.add_argument("--whisper-bin", help="Override whisper-cli binary path")
    p_vt.add_argument("--whisper-model", help="Override ggml whisper model path")

    return parser


def _emit(payload: Any, as_json: bool, human_text: str) -> None:
    if as_json:
        print(format_json(payload))
    else:
        print(human_text)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "doctor" and getattr(args, "init_config", False):
            target = Path(args.config).expanduser() if args.config else None
            created = write_default_config(target, overwrite=False)
            if not as_json:
                print(f"Created config (0600): {created}")

        config = load_config(
            db_dir_override=getattr(args, "db_dir", None),
            config_path_override=getattr(args, "config", None),
            whisper_bin_override=getattr(args, "whisper_bin", None),
            whisper_model_override=getattr(args, "whisper_model", None),
        )
        store = WeChatStore(config.db_dir)

        if args.command == "doctor":
            data = query_doctor(store, config)
            _emit(data, as_json, format_doctor(data))
            return 0

        if args.command == "chats":
            data = query_chats(
                store,
                config,
                query=args.query,
                chat_type=args.chat_type,
                unread_only=args.unread_only,
                include_hidden=args.include_hidden,
                limit=args.limit,
            )
            _emit(data, as_json, format_chats(data))
            return 0

        if args.command == "messages":
            data = query_messages(
                store,
                config,
                chat_query=args.chat,
                since=args.since,
                until=args.until,
                limit=args.limit,
                desc=args.desc,
            )
            _emit(data, as_json, format_messages(data))
            return 0

        if args.command == "search":
            data = query_search(
                store,
                config,
                keyword=args.query,
                chat_query=args.chat,
                since=args.since,
                until=args.until,
                include_biz=args.include_biz,
                limit=args.limit,
            )
            _emit(data, as_json, format_search(data))
            return 0

        if args.command == "pay":
            data = query_pay(
                store,
                merchant=args.merchant,
                since=args.since,
                until=args.until,
                direction=args.direction,
                limit=args.limit,
            )
            _emit(data, as_json, format_pay(data))
            return 0

        if args.command == "biz":
            data = query_biz(
                store,
                account_query=args.account,
                keyword=args.query,
                since=args.since,
                until=args.until,
                exclude_pay=args.exclude_pay,
                limit=args.limit,
            )
            _emit(data, as_json, format_biz(data))
            return 0

        if args.command == "moments":
            if args.interactions:
                data = query_moments_interactions(
                    store,
                    config,
                    user_query=args.user,
                    unread_only=args.unread_only,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                )
                _emit(data, as_json, format_moments_interactions(data))
            else:
                data = query_moments(
                    store,
                    config,
                    user_query=args.user,
                    keyword=args.query,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                )
                _emit(data, as_json, format_moments(data))
            return 0

        if args.command == "solitaires":
            data = query_solitaires(
                store,
                config,
                chat_query=args.chat,
                since=args.since,
                until=args.until,
                limit=args.limit,
            )
            _emit(data, as_json, format_solitaires(data))
            return 0

        if args.command == "friend-requests":
            data = query_friend_requests(
                store,
                direction=args.direction,
                since=args.since,
                until=args.until,
                limit=args.limit,
            )
            _emit(data, as_json, format_friend_requests(data))
            return 0

        if args.command == "voice":
            action = args.voice_action or "list"
            if action == "list":
                data = query_voice_list(
                    store,
                    config,
                    chat_query=args.chat,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                )
                _emit(data, as_json, format_voice_list(data))
                return 0
            if action == "extract":
                data = query_voice_extract(
                    store,
                    config,
                    voice_id=args.voice_id,
                    output_path=Path(args.output).expanduser(),
                    raw=args.raw,
                )
                _emit(
                    data,
                    as_json,
                    f"Extracted voice {data['voice_id']} ({data['format']}) -> {data['output_path']} ({data['bytes_written']} bytes)",
                )
                return 0
            if action == "transcribe":
                data = query_voice_transcribe(
                    store,
                    config,
                    voice_id=args.voice_id,
                    language=args.language,
                    force=args.force,
                )
                human = (
                    f"[{data['time']}] {data['chat_name']} ({data['source']}, {data['format']})\n"
                    f"{data['transcript'] or '(empty transcript)'}"
                )
                _emit(data, as_json, human)
                return 0

        parser.print_help()
        return 1

    except PrivacyBlockedError as exc:
        if as_json:
            print(format_json({"error": "privacy_blocked", "message": str(exc)}))
        else:
            print(f"Blocked by privacy config: {exc}", file=sys.stderr)
        return 2
    except (QueryError, VoiceDecodeError, FileExistsError) as exc:
        if as_json:
            print(format_json({"error": "query_error", "message": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
