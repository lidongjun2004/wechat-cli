"""Command-line interface for wechat-cli."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import DEFAULT_CLI_DB_DIR, DEFAULT_CLI_KEYS_PATH, load_config, write_default_config
from .crypto_sync import SyncError, import_keys_file, sync_databases, verify_keys
from .db import WeChatStore
from .formatters import (
    format_ambiguous_chat,
    format_biz,
    format_chats,
    format_context,
    format_doctor,
    format_favorites,
    format_friend_requests,
    format_json,
    format_keys_verify,
    format_ledger_categories,
    format_ledger_list,
    format_ledger_rules,
    format_ledger_summary,
    format_media_files,
    format_media_images,
    format_messages,
    format_moments,
    format_moments_interactions,
    format_pay,
    format_search,
    format_solitaires,
    format_sync,
    format_unread,
    format_voice_list,
)
from .ledger import (
    DEFAULT_LEDGER_RULES_PATH,
    init_ledger_rules,
    query_ledger_categories,
    query_ledger_list,
    query_ledger_rules_status,
    query_ledger_summary,
)
from .queries import (
    AmbiguousChatError,
    PrivacyBlockedError,
    QueryError,
    query_biz,
    query_chats,
    query_context,
    query_doctor,
    query_favorites,
    query_friend_requests,
    query_media_export,
    query_media_files,
    query_media_images,
    query_messages,
    query_moments,
    query_moments_interactions,
    query_pay,
    query_search,
    query_solitaires,
    query_unread,
    query_voice_extract,
    query_voice_list,
    query_voice_transcribe,
)
from .voice import VoiceDecodeError


def _add_common_flags(parser: argparse.ArgumentParser, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    b = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "--json",
        action="store_true",
        default=b,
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
    parser.add_argument(
        "--keys-file",
        default=d,
        help="Path to keys.json (default: ~/.config/wechat-cli/keys.json or legacy wechat-mcp)",
    )
    parser.add_argument(
        "--source-dir",
        default=d,
        help="Path to encrypted WeChat db_storage directory (auto-detected on macOS)",
    )
    parser.add_argument(
        "--sync",
        dest="pre_sync",
        action="store_true",
        default=b,
        help="Run incremental decrypt sync before executing this query",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-cli",
        description="Read-only CLI & incremental SQLCipher 4 sync engine for WeChat 4.x databases.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_flags(parser, suppress_defaults=False)

    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # doctor
    p_doc = sub.add_parser("doctor", help="Check decrypted DB shards, keys, voice tools, and privacy config")
    _add_common_flags(p_doc, suppress_defaults=True)
    p_doc.add_argument(
        "--init-config",
        action="store_true",
        help="Create a starter ~/.config/wechat-cli/config.json (0600) if missing",
    )

    # keys
    p_keys = sub.add_parser("keys", help="Verify or import SQLCipher / image decryption keys (0600)")
    _add_common_flags(p_keys, suppress_defaults=True)
    keys_sub = p_keys.add_subparsers(dest="keys_action", metavar="<action>")

    p_kv = keys_sub.add_parser("verify", help="Verify Page 1 HMAC & SQLite headers for every DB key")
    _add_common_flags(p_kv, suppress_defaults=True)

    p_ki = keys_sub.add_parser("import", help="Validate and copy keys.json into ~/.config/wechat-cli/keys.json (0600)")
    _add_common_flags(p_ki, suppress_defaults=True)
    p_ki.add_argument("source", nargs="?", help="Source keys.json path (defaults to auto-discovered keys file)")
    p_ki.add_argument("-o", "--output", help=f"Destination path (default: {DEFAULT_CLI_KEYS_PATH})")
    p_ki.add_argument("--force", action="store_true", help="Overwrite existing destination keys.json")

    # sync
    p_sync = sub.add_parser("sync", help="Incrementally decrypt changed WeChat 4.x DBs & WAL via APFS CoW snapshots")
    _add_common_flags(p_sync, suppress_defaults=True)
    p_sync.add_argument("--out-dir", help=f"Target decrypted DB directory (default: {DEFAULT_CLI_DB_DIR})")
    p_sync.add_argument("--db", action="append", dest="only_dbs", help="Filter DBs to sync (repeatable substring, e.g. --db session --db message_0)")
    p_sync.add_argument("--force", action="store_true", help="Force full re-decryption ignoring cached sync state")
    p_sync.add_argument("--watch", action="store_true", help="Continuously run incremental sync on an interval")
    p_sync.add_argument("--interval", type=float, default=30.0, help="Watch interval in seconds (default: 30)")

    # chats
    p_chats = sub.add_parser("chats", help="List recent chats and unread counts")
    _add_common_flags(p_chats, suppress_defaults=True)
    p_chats.add_argument("-q", "--query", help="Filter chats by remark, nickname, or username")
    p_chats.add_argument("--type", dest="chat_type", choices=("all", "dm", "group", "biz"), default="all", help="Filter by chat type")
    p_chats.add_argument("--unread-only", action="store_true", help="Only show chats with unread messages")
    p_chats.add_argument("--include-hidden", action="store_true", help="Include hidden sessions")
    p_chats.add_argument("-n", "--limit", type=int, default=30, help="Maximum chats to return (default: 30)")

    # unread
    p_unread = sub.add_parser("unread", help="Aggregate all unread chats with recent expanded messages")
    _add_common_flags(p_unread, suppress_defaults=True)
    p_unread.add_argument("-n", "--limit", type=int, default=20, help="Maximum unread chats (default: 20)")
    p_unread.add_argument("-m", "--messages-per-chat", type=int, default=5, help="Recent messages per unread chat (default: 5)")
    p_unread.add_argument("--no-groups", dest="include_groups", action="store_false", default=True, help="Exclude group chats")
    p_unread.add_argument("--include-biz", action="store_true", help="Include service/official accounts")
    p_unread.add_argument("--include-hidden", action="store_true", help="Include hidden sessions")

    # messages
    p_msg = sub.add_parser("messages", help="Read messages from a chat with rich content expansion")
    _add_common_flags(p_msg, suppress_defaults=True)
    p_msg.add_argument("chat", help="Chat username, remark, nickname, or substring")
    p_msg.add_argument("--exact", action="store_true", help="Require exact username/remark/nickname match")
    p_msg.add_argument("--since", help="Start time (YYYY-MM-DD, ISO datetime, Unix ts, or 7d/24h/today)")
    p_msg.add_argument("--until", help="End time")
    p_msg.add_argument("-n", "--limit", type=int, default=50, help="Maximum messages to return (default: 50)")
    p_msg.add_argument("--desc", action="store_true", help="Order newest messages first")

    # context
    p_ctx = sub.add_parser("context", help="Read messages surrounding a server_id, local_id, or timestamp anchor")
    _add_common_flags(p_ctx, suppress_defaults=True)
    p_ctx.add_argument("chat", help="Chat username, remark, nickname, or substring")
    p_ctx.add_argument("--server-id", type=int, help="Anchor message server_id")
    p_ctx.add_argument("--local-id", type=int, help="Anchor message local_id")
    p_ctx.add_argument("--timestamp", help="Anchor timestamp (Unix ts, YYYY-MM-DD, or ISO datetime)")
    p_ctx.add_argument("--before", type=int, default=10, help="Messages before anchor (default: 10)")
    p_ctx.add_argument("--after", type=int, default=10, help="Messages after anchor (default: 10)")
    p_ctx.add_argument("--exact", action="store_true", help="Require exact chat name/username match")

    # search
    p_search = sub.add_parser("search", help="Fast full-text search across FTS5 shadow tables, message shards, and biz shards")
    _add_common_flags(p_search, suppress_defaults=True)
    p_search.add_argument("query", help="Search keywords (space-separated terms use AND matching)")
    p_search.add_argument("--chat", help="Restrict search to a single chat")
    p_search.add_argument("--exact", action="store_true", help="Require exact match for --chat")
    p_search.add_argument("--since", help="Start time filter")
    p_search.add_argument("--until", help="End time filter")
    p_search.add_argument("--include-biz", dest="include_biz", action="store_true", default=True, help="Include biz_message_*.db (default: enabled)")
    p_search.add_argument("--no-biz", dest="include_biz", action="store_false", help="Exclude biz_message_*.db shards")
    p_search.add_argument("-n", "--limit", type=int, default=50, help="Maximum results (default: 50)")

    # pay
    p_pay = sub.add_parser("pay", help="Query structured WeChat Pay bills and summaries")
    _add_common_flags(p_pay, suppress_defaults=True)
    p_pay.add_argument("--merchant", help="Filter by merchant, payee, or item description")
    p_pay.add_argument("--since", help="Start time filter")
    p_pay.add_argument("--until", help="End time filter")
    p_pay.add_argument("--direction", choices=("all", "expense", "income", "refund", "summary", "notice"), default="all", help="Filter by bill direction")
    p_pay.add_argument("-n", "--limit", type=int, default=50, help="Maximum bills to return (default: 50)")

    # ledger
    p_ledger = sub.add_parser(
        "ledger",
        help="Zero-manual personal ledger merging WeChat Pay & bank alerts with transfer/refund separation",
    )
    _add_common_flags(p_ledger, suppress_defaults=True)
    ledger_sub = p_ledger.add_subparsers(dest="ledger_action", metavar="<action>")

    p_lsum = ledger_sub.add_parser("summary", help="Summarize real income, net expense, refunds, self-transfers, categories, and card balances")
    _add_common_flags(p_lsum, suppress_defaults=True)
    p_lsum.add_argument("--since", help="Start period (YYYY-MM-DD, YYYY-MM, 30d, this-month, last-month, this-year)")
    p_lsum.add_argument("--until", help="End period (YYYY-MM-DD, YYYY-MM, or relative)")
    p_lsum.add_argument("--rules", help=f"Path to ledger_rules.json (default: {DEFAULT_LEDGER_RULES_PATH})")
    p_lsum.add_argument("--include-sms", dest="include_sms", action="store_true", default=None, help="Include macOS Messages bank SMS alerts (auto-enabled when readable)")
    p_lsum.add_argument("--no-sms", dest="include_sms", action="store_false", help="Disable macOS Messages bank SMS alerts")
    p_lsum.add_argument("--sms-db", dest="sms_db", help="Override macOS Messages chat.db path")

    p_llist = ledger_sub.add_parser("list", help="List itemized deduplicated ledger transactions (supports --csv)")
    _add_common_flags(p_llist, suppress_defaults=True)
    p_llist.add_argument("--since", help="Start period (YYYY-MM-DD, YYYY-MM, 30d, this-month, last-month)")
    p_llist.add_argument("--until", help="End period")
    p_llist.add_argument(
        "--type",
        dest="flow_type",
        choices=("all", "expense", "income", "transfer", "refund"),
        default="all",
        help="Filter by flow_type",
    )
    p_llist.add_argument("--category", help="Filter by category substring")
    p_llist.add_argument("--channel", help="Filter by payment channel (wechat_balance, wechat_bank_card, alipay, apple_pay, bank_card)")
    p_llist.add_argument("--include-refunded", action="store_true", help="Include fully refunded ('bought then returned') expenses in output")
    p_llist.add_argument("-n", "--limit", type=int, default=100, help="Maximum rows displayed (default: 100)")
    p_llist.add_argument("--csv", dest="csv_path", help="Export all matched rows in range to UTF-8 BOM CSV file")
    p_llist.add_argument("--rules", help=f"Path to ledger_rules.json (default: {DEFAULT_LEDGER_RULES_PATH})")
    p_llist.add_argument("--include-sms", dest="include_sms", action="store_true", default=None, help="Include macOS Messages bank SMS alerts (auto-enabled when readable)")
    p_llist.add_argument("--no-sms", dest="include_sms", action="store_false", help="Disable macOS Messages bank SMS alerts")
    p_llist.add_argument("--sms-db", dest="sms_db", help="Override macOS Messages chat.db path")

    p_lcat = ledger_sub.add_parser("categories", help="Show built-in flow types, categories, and channel taxonomy")
    _add_common_flags(p_lcat, suppress_defaults=True)

    p_lrules = ledger_sub.add_parser("rules", help="Inspect or initialize local 0600 ledger_rules.json")
    _add_common_flags(p_lrules, suppress_defaults=True)
    p_lrules.add_argument("rules_action", nargs="?", choices=("show", "init"), default="show", help="show (default) or init")
    p_lrules.add_argument("--rules", help=f"Path to ledger_rules.json (default: {DEFAULT_LEDGER_RULES_PATH})")
    p_lrules.add_argument("--force", action="store_true", help="Overwrite existing rules file when using init")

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
    p_fr.add_argument("--direction", choices=("all", "incoming", "outgoing"), default="all", help="Filter by incoming or outgoing requests")
    p_fr.add_argument("--since", help="Start time filter")
    p_fr.add_argument("--until", help="End time filter")
    p_fr.add_argument("-n", "--limit", type=int, default=30, help="Maximum records (default: 30)")

    # favorites
    p_fav = sub.add_parser("favorites", help="Search and list saved items from favorite.db")
    _add_common_flags(p_fav, suppress_defaults=True)
    p_fav.add_argument("-q", "--query", help="Keyword filter across title, summary, URL, and note body")
    p_fav.add_argument("--type", dest="fav_type", help="Filter by favorite type (text, image, link, file, note, location, chat_record, ...)")
    p_fav.add_argument("--tag", help="Filter by tag name")
    p_fav.add_argument("--since", help="Start time filter")
    p_fav.add_argument("--until", help="End time filter")
    p_fav.add_argument("-n", "--limit", type=int, default=30, help="Maximum items (default: 30)")

    # media
    p_media = sub.add_parser("media", help="Search indexed files/images via hardlink.db and decrypt V4 .dat images")
    _add_common_flags(p_media, suppress_defaults=True)
    media_sub = p_media.add_subparsers(dest="media_action", metavar="<action>")

    p_mf = media_sub.add_parser("files", help="Search indexed chat files in hardlink.db")
    _add_common_flags(p_mf, suppress_defaults=True)
    p_mf.add_argument("-q", "--query", help="Filename substring filter")
    p_mf.add_argument("--ext", help="File extension filter (e.g. pdf, docx)")
    p_mf.add_argument("--since", help="Start modify_time filter")
    p_mf.add_argument("--until", help="End modify_time filter")
    p_mf.add_argument("-n", "--limit", type=int, default=30, help="Maximum files (default: 30)")

    p_mi = media_sub.add_parser("images", help="Search indexed chat images in hardlink.db")
    _add_common_flags(p_mi, suppress_defaults=True)
    p_mi.add_argument("-q", "--query", help="Filename/MD5 substring filter")
    p_mi.add_argument("--chat", help="Filter by chat username or display name")
    p_mi.add_argument("--since", help="Start modify_time filter")
    p_mi.add_argument("--until", help="End modify_time filter")
    p_mi.add_argument("-n", "--limit", type=int, default=30, help="Maximum images (default: 30)")

    p_me = media_sub.add_parser("export", help="Decrypt a V4 .dat image or copy a file by rowid, MD5, or local path")
    _add_common_flags(p_me, suppress_defaults=True)
    p_me.add_argument("target", help="Media rowid, MD5 hash, or absolute path to .dat / file")
    p_me.add_argument("-o", "--output", required=True, help="Output file path (extension auto-adjusted if omitted)")
    p_me.add_argument("--kind", choices=("auto", "image", "file"), default="auto", help="Disambiguate rowid lookup")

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
            keys_path_override=getattr(args, "keys_file", None),
            source_dir_override=getattr(args, "source_dir", None),
            whisper_bin_override=getattr(args, "whisper_bin", None),
            whisper_model_override=getattr(args, "whisper_model", None),
        )

        # Optional pre-query incremental sync when --sync flag is passed on query commands
        if getattr(args, "pre_sync", False) and args.command not in ("sync", "keys"):
            if not config.keys_path:
                raise SyncError("Cannot --sync: keys.json not found. Run `wechat-cli keys import` first.")
            if not config.source_db_dir:
                raise SyncError("Cannot --sync: encrypted WeChat db_storage directory not found.")
            sync_databases(
                keys_path=config.keys_path,
                source_db_dir=config.source_db_dir,
                target_db_dir=config.db_dir,
            )

        if args.command == "keys":
            action = args.keys_action or "verify"
            if action == "verify":
                if not config.keys_path:
                    raise SyncError("keys.json not found. Pass --keys-file or run `wechat-cli keys import <path>`.")
                data = verify_keys(config.keys_path, config.source_db_dir)
                _emit(data, as_json, format_keys_verify(data))
                return 0 if data["ok"] else 1
            if action == "import":
                src = Path(args.source).expanduser() if args.source else config.keys_path
                if not src or not src.is_file():
                    raise SyncError("Source keys.json path not found.")
                dst = Path(args.output).expanduser() if args.output else DEFAULT_CLI_KEYS_PATH.expanduser()
                data = import_keys_file(src, dst, overwrite=args.force)
                _emit(
                    data,
                    as_json,
                    f"Imported {data['db_keys_count']} DB keys -> {data['imported_to']} ({data['mode']})",
                )
                return 0

        if args.command == "sync":
            if not config.keys_path:
                raise SyncError("keys.json not found. Pass --keys-file or run `wechat-cli keys import`.")
            if not config.source_db_dir:
                raise SyncError("Encrypted WeChat db_storage directory not found. Pass --source-dir.")
            target_dir = (
                Path(args.out_dir).expanduser()
                if args.out_dir
                else (Path(args.db_dir).expanduser() if args.db_dir else DEFAULT_CLI_DB_DIR.expanduser())
            )
            if args.watch:
                interval = max(2.0, float(args.interval))
                try:
                    while True:
                        data = sync_databases(
                            keys_path=config.keys_path,
                            source_db_dir=config.source_db_dir,
                            target_db_dir=target_dir,
                            only_dbs=args.only_dbs,
                            force=False,
                        )
                        _emit(data, as_json, format_sync(data))
                        sys.stdout.flush()
                        time.sleep(interval)
                except KeyboardInterrupt:
                    return 0
            data = sync_databases(
                keys_path=config.keys_path,
                source_db_dir=config.source_db_dir,
                target_db_dir=target_dir,
                only_dbs=args.only_dbs,
                force=args.force,
            )
            _emit(data, as_json, format_sync(data))
            return 0 if data["ok"] else 1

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

        if args.command == "unread":
            data = query_unread(
                store,
                config,
                limit=args.limit,
                messages_per_chat=args.messages_per_chat,
                include_groups=args.include_groups,
                include_biz=args.include_biz,
                include_hidden=args.include_hidden,
            )
            _emit(data, as_json, format_unread(data))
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
                exact=args.exact,
            )
            _emit(data, as_json, format_messages(data))
            return 0

        if args.command == "context":
            data = query_context(
                store,
                config,
                chat_query=args.chat,
                server_id=args.server_id,
                local_id=args.local_id,
                timestamp=args.timestamp,
                before=args.before,
                after=args.after,
                exact=args.exact,
            )
            _emit(data, as_json, format_context(data))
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
                exact_chat=args.exact,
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

        if args.command == "ledger":
            action = args.ledger_action or "summary"
            rules_override = Path(args.rules).expanduser() if getattr(args, "rules", None) else None
            if action == "categories":
                data = query_ledger_categories()
                _emit(data, as_json, format_ledger_categories(data))
                return 0
            if action == "rules":
                if getattr(args, "rules_action", "show") == "init":
                    created = init_ledger_rules(rules_override, overwrite=bool(getattr(args, "force", False)))
                    data = query_ledger_rules_status(created)
                    data["created"] = True
                    _emit(data, as_json, f"Created ledger rules (0600): {created}\n" + format_ledger_rules(data))
                    return 0
                data = query_ledger_rules_status(rules_override)
                _emit(data, as_json, format_ledger_rules(data))
                return 0
            sms_db_override = Path(args.sms_db).expanduser() if getattr(args, "sms_db", None) else None
            include_sms_flag = getattr(args, "include_sms", None)
            if action == "list":
                csv_out = Path(args.csv_path).expanduser() if getattr(args, "csv_path", None) else None
                data = query_ledger_list(
                    store,
                    config,
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None),
                    flow_type=getattr(args, "flow_type", "all"),
                    category=getattr(args, "category", None),
                    channel=getattr(args, "channel", None),
                    include_refunded=bool(getattr(args, "include_refunded", False)),
                    limit=getattr(args, "limit", 100),
                    csv_path=csv_out,
                    rules_path=rules_override,
                    include_sms=include_sms_flag,
                    sms_db_path=sms_db_override,
                )
                _emit(data, as_json, format_ledger_list(data))
                return 0
            # default: summary
            data = query_ledger_summary(
                store,
                config,
                since=getattr(args, "since", None),
                until=getattr(args, "until", None),
                rules_path=rules_override,
                include_sms=include_sms_flag,
                sms_db_path=sms_db_override,
            )
            _emit(data, as_json, format_ledger_summary(data))
            return 0

        if args.command == "biz":
            data = query_biz(
                store,
                config,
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
                config,
                direction=args.direction,
                since=args.since,
                until=args.until,
                limit=args.limit,
            )
            _emit(data, as_json, format_friend_requests(data))
            return 0

        if args.command == "favorites":
            data = query_favorites(
                store,
                config,
                query=args.query,
                fav_type=args.fav_type,
                tag=args.tag,
                since=args.since,
                until=args.until,
                limit=args.limit,
            )
            _emit(data, as_json, format_favorites(data))
            return 0

        if args.command == "media":
            action = args.media_action or "files"
            if action == "files":
                data = query_media_files(
                    store,
                    config,
                    query=getattr(args, "query", None),
                    ext=getattr(args, "ext", None),
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None),
                    limit=getattr(args, "limit", 30),
                )
                _emit(data, as_json, format_media_files(data))
                return 0
            if action == "images":
                data = query_media_images(
                    store,
                    config,
                    query=getattr(args, "query", None),
                    chat_query=getattr(args, "chat", None),
                    since=getattr(args, "since", None),
                    until=getattr(args, "until", None),
                    limit=getattr(args, "limit", 30),
                )
                _emit(data, as_json, format_media_images(data))
                return 0
            if action == "export":
                data = query_media_export(
                    store,
                    config,
                    target=args.target,
                    output_path=Path(args.output).expanduser(),
                    kind=args.kind,
                )
                _emit(
                    data,
                    as_json,
                    f"Exported {data['kind']} ({data['cipher']}, {data['extension']}) -> {data['output_path']} ({data['bytes_written']} bytes)",
                )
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
    except AmbiguousChatError as exc:
        if as_json:
            print(
                format_json(
                    {
                        "error": "ambiguous_chat",
                        "message": str(exc),
                        "query": exc.query,
                        "candidates": exc.candidates,
                    }
                )
            )
        else:
            print(format_ambiguous_chat(exc.query, exc.candidates), file=sys.stderr)
        return 3
    except (QueryError, SyncError, VoiceDecodeError, FileExistsError) as exc:
        if as_json:
            print(format_json({"error": "query_error", "message": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
