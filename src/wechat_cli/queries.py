"""High-level read-only query services for all wechat-cli subcommands."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from .config import AppConfig
from .crypto_sync import SyncError, decrypt_wechat_dat, load_keys_file
from .db import (
    WeChatStore,
    decode_bytes_safe,
    decompress_content,
    md5_hex,
    open_readonly_db,
)
from .parsers import (
    FRIEND_SCENE_MAP,
    extract_voice_cached_transcript,
    format_bytes,
    parse_biz_record,
    parse_favorite_item,
    parse_fmessage_detail,
    parse_message,
    parse_moment_xml,
    parse_pay_record,
    parse_solitaire_record,
)
from .voice import (
    decode_voice_to_wav,
    detect_voice_format,
    find_libopus,
    has_pilk,
    transcribe_voice_blob,
)

WECHAT_PAY_USERNAME = "gh_3dfda90e39d6"
TODO_ONLY_NOTICE = "Privacy boundary (todo_only): extract action items only; do not summarize casual chat."
_RELATIVE_RE = re.compile(r"^(\d+)([smhdw])$", re.IGNORECASE)


class QueryError(RuntimeError):
    """Raised when a requested query cannot be satisfied."""


class PrivacyBlockedError(QueryError):
    """Raised when a chat is blocked by excluded_chats in local privacy config."""


class AmbiguousChatError(QueryError):
    """Raised when a fuzzy chat query matches multiple distinct chats."""

    def __init__(self, query: str, candidates: list[dict[str, Any]]) -> None:
        self.query = query
        self.candidates = candidates
        names = ", ".join(f"{c['display_name']} ({c['username']})" for c in candidates[:5])
        super().__init__(f"Ambiguous chat query {query!r}; candidates: {names}")


def format_timestamp(ts: int | None) -> str:
    """Format Unix timestamp (seconds) into local YYYY-MM-DD HH:MM:SS string."""
    if not ts or ts <= 0:
        return ""
    return dt.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def parse_time_bound(value: str | None, is_end: bool = False) -> int | None:
    """Parse flexible time strings (Unix ts, YYYY-MM-DD, ISO datetime, today/yesterday/7d/24h)."""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)

    now = dt.datetime.now()
    lower = raw.lower()
    if lower == "today":
        base = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if is_end:
            base = base.replace(hour=23, minute=59, second=59)
        return int(base.timestamp())
    if lower == "yesterday":
        base = (now - dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if is_end:
            base = base.replace(hour=23, minute=59, second=59)
        return int(base.timestamp())

    rel = _RELATIVE_RE.match(lower)
    if rel:
        amount = int(rel.group(1))
        unit = rel.group(2)
        delta_map = {
            "s": dt.timedelta(seconds=amount),
            "m": dt.timedelta(minutes=amount),
            "h": dt.timedelta(hours=amount),
            "d": dt.timedelta(days=amount),
            "w": dt.timedelta(weeks=amount),
        }
        return int((now - delta_map[unit]).timestamp())

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed = dt.datetime.strptime(raw, "%Y-%m-%d")
        if is_end:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        return int(parsed.timestamp())

    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return int(parsed.timestamp())
    except ValueError as exc:
        raise QueryError(f"Unsupported time format: {value!r}") from exc


def _chat_privacy_idents(store: WeChatStore, username: str) -> tuple[str, str, str, str]:
    contact = store.contacts().get(username)
    display_name = store.display_name(username)
    remark = contact.remark if contact else ""
    nick_name = contact.nick_name if contact else ""
    return username, display_name, remark, nick_name


def _check_db_file(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"path": str(path) if path else None, "exists": False, "readable": False, "size_bytes": 0, "tables": 0}
    size = path.stat().st_size
    try:
        with open_readonly_db(path) as conn:
            tables = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        return {
            "path": path.name,
            "exists": True,
            "readable": True,
            "size_bytes": size,
            "tables": int(tables),
        }
    except sqlite3.Error as exc:
        return {
            "path": path.name,
            "exists": True,
            "readable": False,
            "size_bytes": size,
            "tables": 0,
            "error": str(exc),
        }


def query_doctor(store: WeChatStore, config: AppConfig) -> dict[str, Any]:
    """Inspect database shard integrity, sync readiness, voice dependencies, and privacy config."""
    inv = store.inventory
    db_report: dict[str, Any] = {
        "message_shards": [_check_db_file(p) for p in inv.message_dbs],
        "biz_message_shards": [_check_db_file(p) for p in inv.biz_message_dbs],
        "media_shards": [_check_db_file(p) for p in inv.media_dbs],
        "message_fts.db": _check_db_file(inv.fts_db),
        "contact.db": _check_db_file(inv.contact_db),
        "session.db": _check_db_file(inv.session_db),
        "sns.db": _check_db_file(inv.sns_db),
        "solitaire.db": _check_db_file(inv.solitaire_db),
        "general.db": _check_db_file(inv.general_db),
        "favorite.db": _check_db_file(inv.favorite_db),
        "hardlink.db": _check_db_file(inv.hardlink_db),
    }

    warnings = list(config.warnings)
    if not inv.db_dir.is_dir():
        warnings.append(f"Decrypted DB directory not found: {inv.db_dir}")
    if not inv.message_dbs:
        warnings.append("No message_*.db shards found.")

    libopus = find_libopus()
    pilk_ok = has_pilk()
    whisper_bin = str(config.whisper_bin) if config.whisper_bin else None
    whisper_model = str(config.whisper_model) if config.whisper_model else None

    core_ok = (
        inv.db_dir.is_dir()
        and any(item["readable"] for item in db_report["message_shards"])
        and db_report["contact.db"]["readable"]
        and db_report["session.db"]["readable"]
    )

    from .ledger import query_ledger_rules_status
    from .sms_bank import inspect_mac_sms_db

    ledger_rules_info = query_ledger_rules_status()
    mac_sms_info = inspect_mac_sms_db()
    warnings.extend(ledger_rules_info["warnings"])

    return {
        "ok": core_ok,
        "db_dir": str(inv.db_dir),
        "db_dir_exists": inv.db_dir.is_dir(),
        "sync": {
            "keys_path": str(config.keys_path) if config.keys_path else None,
            "keys_exists": bool(config.keys_path and config.keys_path.is_file()),
            "source_db_dir": str(config.source_db_dir) if config.source_db_dir else None,
            "source_exists": bool(config.source_db_dir and config.source_db_dir.is_dir()),
            "sync_ready": bool(
                config.keys_path
                and config.keys_path.is_file()
                and config.source_db_dir
                and config.source_db_dir.is_dir()
            ),
        },
        "databases": db_report,
        "voice": {
            "libopus": libopus,
            "pilk": pilk_ok,
            "whisper_bin": whisper_bin,
            "whisper_model": whisper_model,
            "opus_ready": bool(libopus),
            "silk_ready": pilk_ok,
            "whisper_ready": bool(whisper_bin and whisper_model),
        },
        "privacy": {
            "config_path": str(config.config_path),
            "exists": config.config_exists,
            "mode": config.config_mode_octal,
            "mode_ok": config.config_mode_ok,
            "excluded_count": len(config.privacy.excluded_chats),
            "todo_only_count": len(config.privacy.todo_only_chats),
        },
        "ledger_rules": ledger_rules_info,
        "mac_sms": mac_sms_info,
        "warnings": warnings,
    }


def query_chats(
    store: WeChatStore,
    config: AppConfig,
    query: str | None = None,
    chat_type: str = "all",
    unread_only: bool = False,
    include_hidden: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """List recent sessions from session.db with contact resolution and privacy filtering."""
    session_db = store.inventory.session_db
    if not session_db or not session_db.is_file():
        raise QueryError(f"session.db not found under {store.db_dir}")

    ql = (query or "").strip().lower()
    chats: list[dict[str, Any]] = []

    with open_readonly_db(session_db) as conn:
        rows = conn.execute(
            """
            SELECT username, unread_count, is_hidden, summary, last_timestamp,
                   sort_timestamp, last_msg_type, last_msg_sender, last_sender_display_name
            FROM SessionTable
            ORDER BY COALESCE(sort_timestamp, last_timestamp, 0) DESC, last_timestamp DESC
            """
        ).fetchall()

    for (
        username,
        unread_count,
        is_hidden,
        summary,
        last_ts,
        sort_ts,
        last_msg_type,
        last_sender,
        last_sender_name,
    ) in rows:
        uname = str(username or "")
        if not uname:
            continue
        if not include_hidden and int(is_hidden or 0) != 0:
            continue

        _, display_name, remark, nick_name = _chat_privacy_idents(store, uname)
        if config.privacy.is_excluded(uname, display_name, remark, nick_name):
            continue

        ctype = store.chat_type(uname)
        if chat_type != "all" and ctype != chat_type:
            continue

        unread = int(unread_count or 0)
        if unread_only and unread <= 0:
            continue

        if ql:
            haystack = " ".join((uname, display_name, remark, nick_name)).lower()
            if ql not in haystack:
                continue

        boundary = config.privacy.boundary_for(uname, display_name, remark, nick_name)
        ts = int(last_ts or sort_ts or 0)
        entry: dict[str, Any] = {
            "username": uname,
            "display_name": display_name,
            "remark": remark,
            "nick_name": nick_name,
            "chat_type": ctype,
            "unread_count": unread,
            "last_timestamp": ts,
            "last_time": format_timestamp(ts),
            "summary": str(summary or ""),
            "last_msg_type": int(last_msg_type or 0),
            "last_sender": str(last_sender or ""),
            "last_sender_name": str(last_sender_name or ""),
        }
        if boundary:
            entry["privacy_boundary"] = boundary
            if boundary == "todo_only":
                entry["privacy_notice"] = TODO_ONLY_NOTICE
        chats.append(entry)
        if len(chats) >= limit:
            break

    return {"count": len(chats), "chats": chats}


def _resolve_chat_or_error(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str,
    exact: bool = False,
    require_messages: bool = True,
) -> tuple[str, str, str | None]:
    cands = store.resolve_chat_candidates(chat_query, exact=exact, require_messages=require_messages)
    if not cands and require_messages:
        # Check if chat exists at all without message table (or is excluded)
        all_cands = store.resolve_chat_candidates(chat_query, exact=exact, require_messages=False)
        for cand in all_cands:
            idents = _chat_privacy_idents(store, cand.username)
            if config.privacy.is_excluded(*idents, chat_query):
                raise PrivacyBlockedError(f"Chat {cand.username!r} is excluded by privacy config.")
        if config.privacy.is_excluded(chat_query):
            raise PrivacyBlockedError(f"Chat {chat_query!r} is excluded by privacy config.")
        if all_cands:
            raise QueryError(
                f"Chat {all_cands[0].display_name!r} ({all_cands[0].username}) has no local message table."
            )
        raise QueryError(f"Chat not found: {chat_query!r}")

    if not cands:
        if config.privacy.is_excluded(chat_query):
            raise PrivacyBlockedError(f"Chat {chat_query!r} is excluded by privacy config.")
        raise QueryError(f"Chat not found: {chat_query!r}")

    # Filter out excluded chats from candidate disambiguation unless exact direct target
    visible_cands = []
    for cand in cands:
        idents = _chat_privacy_idents(store, cand.username)
        if config.privacy.is_excluded(*idents, chat_query):
            if cand.match_rank <= 1 or len(cands) == 1:
                raise PrivacyBlockedError(f"Chat {cand.username!r} is excluded by privacy config.")
            continue
        visible_cands.append(cand)

    if not visible_cands:
        raise PrivacyBlockedError(f"Chat {chat_query!r} is excluded by privacy config.")

    best = visible_cands[0]
    # If fuzzy substring (remark/nickname/title) matched multiple chats, raise AmbiguousChatError
    # ranked by session recency so a single remark match never silently hides active group matches.
    if best.match_rank >= 2:
        fuzzy_pool = [c for c in visible_cands if c.match_rank in (2, 3)]
        if len(fuzzy_pool) <= 1:
            fuzzy_pool = [c for c in visible_cands if c.match_rank == best.match_rank]
        if len(fuzzy_pool) > 1:
            fuzzy_pool.sort(
                key=lambda c: (0 if c.has_session else 1, -c.last_timestamp, c.match_rank, c.display_name)
            )
            top_dicts = [
                {
                    "username": c.username,
                    "display_name": c.display_name,
                    "chat_type": c.chat_type,
                    "last_timestamp": c.last_timestamp,
                    "last_time": format_timestamp(c.last_timestamp),
                }
                for c in fuzzy_pool[:8]
            ]
            raise AmbiguousChatError(chat_query, top_dicts)

    idents = _chat_privacy_idents(store, best.username)
    boundary = config.privacy.boundary_for(*idents)
    return best.username, best.display_name, boundary


def _format_msg_row(
    store: WeChatStore,
    name2id: dict[int, str],
    row: tuple[Any, ...],
    is_group: bool,
) -> dict[str, Any]:
    (
        local_id,
        server_id,
        local_type,
        real_sender_id,
        create_time,
        msg_content,
        comp_content,
        packed_info,
        ct_flag,
    ) = row
    text = decompress_content(msg_content, ct_flag)
    if not text and comp_content:
        text = decompress_content(comp_content, None)
    parsed = parse_message(
        local_type=int(local_type or 0),
        content=text,
        packed_info_data=bytes(packed_info) if packed_info else None,
        is_group=is_group,
    )
    sender_id = parsed.sender_from_content or name2id.get(int(real_sender_id or 0), "")
    sender_name = store.display_name(sender_id) if sender_id else ""
    return {
        "local_id": int(local_id),
        "server_id": int(server_id or 0),
        "create_time": int(create_time or 0),
        "time": format_timestamp(create_time),
        "local_type": int(local_type or 0),
        "kind": parsed.kind,
        "sender": sender_id,
        "sender_name": sender_name,
        "summary": parsed.summary,
        "extra": parsed.extra,
    }


def _fetch_chat_messages(
    store: WeChatStore,
    username: str,
    since_ts: int | None = None,
    until_ts: int | None = None,
    limit: int = 50,
    desc: bool = False,
) -> list[dict[str, Any]]:
    shards = store.find_chat_shards(username, include_biz=True)
    if not shards:
        return []
    is_group = username.endswith("@chatroom")
    collected: list[dict[str, Any]] = []

    for shard_path, table_name in shards:
        with open_readonly_db(shard_path) as conn:
            name2id = store.load_name2id(conn)
            where_clauses: list[str] = []
            params: list[Any] = []
            if since_ts is not None:
                where_clauses.append("create_time >= ?")
                params.append(since_ts)
            if until_ts is not None:
                where_clauses.append("create_time <= ?")
                params.append(until_ts)
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            sql = (
                f"SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                f"message_content, compress_content, packed_info_data, WCDB_CT_message_content "
                f"FROM {table_name} {where_sql} "
                f"ORDER BY create_time DESC, local_id DESC LIMIT ?"
            )
            for row in conn.execute(sql, [*params, limit]).fetchall():
                collected.append(_format_msg_row(store, name2id, row, is_group))

    collected.sort(key=lambda m: (m["create_time"], m["local_id"]), reverse=True)
    collected = collected[:limit]
    if not desc:
        collected.reverse()
    return collected


def query_messages(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    desc: bool = False,
    exact: bool = False,
) -> dict[str, Any]:
    """Read messages for a single chat across message_*.db and biz_message_*.db shards."""
    username, display_name, boundary = _resolve_chat_or_error(
        store, config, chat_query, exact=exact, require_messages=True
    )
    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)

    collected = _fetch_chat_messages(
        store, username, since_ts=since_ts, until_ts=until_ts, limit=limit, desc=desc
    )
    if not collected and not store.find_chat_shards(username, include_biz=True):
        raise QueryError(f"No message table found for chat {display_name} ({username})")

    result: dict[str, Any] = {
        "chat": username,
        "chat_name": display_name,
        "chat_type": store.chat_type(username),
        "count": len(collected),
        "messages": collected,
    }
    if boundary:
        result["privacy_boundary"] = boundary
        if boundary == "todo_only":
            result["privacy_notice"] = TODO_ONLY_NOTICE
    return result


def query_unread(
    store: WeChatStore,
    config: AppConfig,
    limit: int = 20,
    messages_per_chat: int = 5,
    include_groups: bool = True,
    include_biz: bool = False,
    include_hidden: bool = False,
) -> dict[str, Any]:
    """Aggregate all unread chats together with their recent expanded messages."""
    chats_res = query_chats(
        store,
        config,
        unread_only=True,
        include_hidden=include_hidden,
        limit=max(limit * 3, 100),
    )

    items: list[dict[str, Any]] = []
    total_unread = 0
    for chat in chats_res["chats"]:
        ctype = chat["chat_type"]
        if not include_groups and ctype == "group":
            continue
        if not include_biz and ctype == "biz":
            continue
        fetch_n = max(1, min(messages_per_chat, max(chat["unread_count"], messages_per_chat)))
        msgs = _fetch_chat_messages(store, chat["username"], limit=fetch_n, desc=False)
        entry = dict(chat)
        entry["messages"] = msgs
        items.append(entry)
        total_unread += chat["unread_count"]
        if len(items) >= limit:
            break

    return {"count": len(items), "total_unread": total_unread, "chats": items}


def query_context(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str,
    server_id: int | None = None,
    local_id: int | None = None,
    timestamp: str | None = None,
    before: int = 10,
    after: int = 10,
    exact: bool = False,
) -> dict[str, Any]:
    """Fetch surrounding context messages around a server_id, local_id, or timestamp anchor."""
    if server_id is None and local_id is None and not timestamp:
        raise QueryError("Specify one anchor: --server-id, --local-id, or --timestamp")

    username, display_name, boundary = _resolve_chat_or_error(
        store, config, chat_query, exact=exact, require_messages=True
    )
    shards = store.find_chat_shards(username, include_biz=True)
    if not shards:
        raise QueryError(f"No message table found for chat {display_name} ({username})")

    is_group = username.endswith("@chatroom")
    anchor_ts: int | None = None
    anchor_local_id: int | None = None
    anchor_shard: tuple[Path, str] | None = None

    if server_id is not None or local_id is not None:
        for shard_path, table_name in shards:
            with open_readonly_db(shard_path) as conn:
                if server_id is not None:
                    row = conn.execute(
                        f"SELECT local_id, create_time FROM {table_name} WHERE server_id = ? LIMIT 1",
                        (server_id,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        f"SELECT local_id, create_time FROM {table_name} WHERE local_id = ? LIMIT 1",
                        (local_id,),
                    ).fetchone()
                if row:
                    anchor_local_id = int(row[0])
                    anchor_ts = int(row[1])
                    anchor_shard = (shard_path, table_name)
                    break
        if anchor_ts is None or anchor_shard is None:
            raise QueryError(
                f"Anchor message not found in {display_name} "
                f"(server_id={server_id}, local_id={local_id})"
            )
    else:
        target_ts = parse_time_bound(timestamp, is_end=False)
        assert target_ts is not None
        best_diff: int | None = None
        for shard_path, table_name in shards:
            with open_readonly_db(shard_path) as conn:
                row = conn.execute(
                    f"SELECT local_id, create_time FROM {table_name} "
                    f"ORDER BY ABS(create_time - ?) ASC LIMIT 1",
                    (target_ts,),
                ).fetchone()
                if row:
                    diff = abs(int(row[1]) - target_ts)
                    if best_diff is None or diff < best_diff:
                        best_diff = diff
                        anchor_local_id = int(row[0])
                        anchor_ts = int(row[1])
                        anchor_shard = (shard_path, table_name)
        if anchor_ts is None or anchor_shard is None:
            raise QueryError(f"No messages found near {timestamp!r} in {display_name}")

    shard_path, table_name = anchor_shard
    cols = (
        "local_id, server_id, local_type, real_sender_id, create_time, "
        "message_content, compress_content, packed_info_data, WCDB_CT_message_content"
    )
    with open_readonly_db(shard_path) as conn:
        name2id = store.load_name2id(conn)
        before_rows = conn.execute(
            f"SELECT {cols} FROM {table_name} "
            f"WHERE (create_time < ?) OR (create_time = ? AND local_id < ?) "
            f"ORDER BY create_time DESC, local_id DESC LIMIT ?",
            (anchor_ts, anchor_ts, anchor_local_id, max(0, before)),
        ).fetchall()
        anchor_rows = conn.execute(
            f"SELECT {cols} FROM {table_name} WHERE local_id = ? LIMIT 1",
            (anchor_local_id,),
        ).fetchall()
        after_rows = conn.execute(
            f"SELECT {cols} FROM {table_name} "
            f"WHERE (create_time > ?) OR (create_time = ? AND local_id > ?) "
            f"ORDER BY create_time ASC, local_id ASC LIMIT ?",
            (anchor_ts, anchor_ts, anchor_local_id, max(0, after)),
        ).fetchall()

    before_rows.reverse()
    messages: list[dict[str, Any]] = []
    for row in (*before_rows, *anchor_rows, *after_rows):
        formatted = _format_msg_row(store, name2id, row, is_group)
        formatted["is_anchor"] = formatted["local_id"] == anchor_local_id
        messages.append(formatted)

    result: dict[str, Any] = {
        "chat": username,
        "chat_name": display_name,
        "anchor_local_id": anchor_local_id,
        "anchor_time": format_timestamp(anchor_ts),
        "count": len(messages),
        "messages": messages,
    }
    if boundary:
        result["privacy_boundary"] = boundary
        if boundary == "todo_only":
            result["privacy_notice"] = TODO_ONLY_NOTICE
    return result


def _split_search_terms(keyword: str) -> list[str]:
    terms = [t.strip() for t in keyword.split() if t.strip()]
    return terms or ([keyword.strip()] if keyword.strip() else [])


def _matches_all_terms(text_lower: str, terms_lower: list[str]) -> bool:
    return all(t in text_lower for t in terms_lower)


def _search_via_fts_shadow(
    store: WeChatStore,
    config: AppConfig,
    terms: list[str],
    target_username: str | None,
    since_ts: int | None,
    until_ts: int | None,
    limit: int,
) -> list[dict[str, Any]]:
    fts_db = store.inventory.fts_db
    if not fts_db or not fts_db.is_file():
        return []

    raw_candidates: list[tuple[int, int, int, int, int, str]] = []
    # Each tuple: (create_time, local_id, local_type, session_id, sender_id, content)
    with open_readonly_db(fts_db) as fconn:
        n2i_exists = fconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='name2id'"
        ).fetchone()
        if not n2i_exists:
            return []
        fts_n2i = {
            int(rowid): str(uname)
            for rowid, uname in fconn.execute("SELECT rowid, username FROM name2id").fetchall()
            if uname
        }
        target_sids: list[int] | None = None
        if target_username:
            target_sids = [rid for rid, u in fts_n2i.items() if u == target_username]
            if not target_sids:
                return []

        content_tables = [
            str(r[0])
            for r in fconn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'message_fts_v4_%_content'"
            ).fetchall()
        ]
        if not content_tables:
            return []

        where_parts = ["c0 LIKE ?" for _ in terms]
        base_params: list[Any] = [f"%{t}%" for t in terms]
        if target_sids is not None:
            placeholders = ",".join("?" for _ in target_sids)
            where_parts.append(f"c4 IN ({placeholders})")
            base_params.extend(target_sids)
        if since_ts is not None:
            where_parts.append("c6 >= ?")
            base_params.append(since_ts)
        if until_ts is not None:
            where_parts.append("c6 <= ?")
            base_params.append(until_ts)

        where_sql = " AND ".join(where_parts)
        # Use PK reverse scan (ORDER BY id DESC) for ~250x faster shadow-table lookup,
        # then merge-sort by true create_time (c6) in Python across all 4 shadow shards.
        per_table_limit = max(limit * 4, 120)

        for tbl in content_tables:
            sql = (
                f"SELECT c6, c1, c3, c4, c5, c0 "
                f"FROM {tbl} WHERE {where_sql} "
                f"ORDER BY id DESC LIMIT ?"
            )
            for row in fconn.execute(sql, [*base_params, per_table_limit]).fetchall():
                ct, lid, ltype, sid, sender_id, text = row
                raw_candidates.append(
                    (
                        int(ct or 0),
                        int(lid or 0),
                        int(ltype or 0),
                        int(sid or 0),
                        int(sender_id or 0),
                        str(text or ""),
                    )
                )

    raw_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    # Filter excluded chats and trim to limit
    filtered: list[tuple[int, int, int, str, str, str, str | None]] = []
    for ct, lid, ltype, sid, sender_id, text in raw_candidates:
        chat_user = fts_n2i.get(sid, f"session_{sid}")
        _, chat_name, remark, nick = _chat_privacy_idents(store, chat_user)
        if config.privacy.is_excluded(chat_user, chat_name, remark, nick):
            continue
        boundary = config.privacy.boundary_for(chat_user, chat_name, remark, nick)
        sender_user = fts_n2i.get(sender_id, "")
        filtered.append((ct, lid, ltype, chat_user, sender_user, text, boundary))
        if len(filtered) >= limit:
            break

    # Batch-enrich hits from real message shards to obtain server_id and clean rich-message summaries
    by_chat: dict[str, set[int]] = {}
    for _, lid, _, chat_user, _, _, _ in filtered:
        if lid > 0:
            by_chat.setdefault(chat_user, set()).add(lid)

    enriched: dict[tuple[str, int], dict[str, Any]] = {}
    for chat_user, lids in by_chat.items():
        shards = store.find_chat_shards(chat_user, include_biz=False)
        is_group = chat_user.endswith("@chatroom")
        lid_list = sorted(lids)
        placeholders = ",".join("?" for _ in lid_list)
        for shard_path, table_name in shards:
            with open_readonly_db(shard_path) as conn:
                name2id = store.load_name2id(conn)
                rows = conn.execute(
                    f"SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                    f"message_content, compress_content, packed_info_data, WCDB_CT_message_content "
                    f"FROM {table_name} WHERE local_id IN ({placeholders})",
                    lid_list,
                ).fetchall()
                for row in rows:
                    fmt = _format_msg_row(store, name2id, row, is_group)
                    enriched[(chat_user, fmt["local_id"])] = fmt

    results: list[dict[str, Any]] = []
    for ct, lid, ltype, chat_user, sender_user, fts_text, boundary in filtered:
        chat_name = store.display_name(chat_user)
        real = enriched.get((chat_user, lid))
        if real:
            entry: dict[str, Any] = {
                "chat": chat_user,
                "chat_name": chat_name,
                "source": "message",
                "local_id": real["local_id"],
                "server_id": real["server_id"],
                "create_time": real["create_time"],
                "time": real["time"],
                "kind": real["kind"],
                "sender": real["sender"] or sender_user,
                "sender_name": real["sender_name"] or (store.display_name(sender_user) if sender_user else ""),
                "summary": real["summary"],
            }
        else:
            entry = {
                "chat": chat_user,
                "chat_name": chat_name,
                "source": "message",
                "local_id": lid,
                "server_id": 0,
                "create_time": ct,
                "time": format_timestamp(ct),
                "kind": "text" if (ltype & 0xFFFFFFFF) == 1 else f"type_{ltype & 0xFFFFFFFF}",
                "sender": sender_user,
                "sender_name": store.display_name(sender_user) if sender_user else "",
                "summary": fts_text.strip(),
            }
        if boundary:
            entry["privacy_boundary"] = boundary
        results.append(entry)
    return results


def _search_shards_exhaustive(
    store: WeChatStore,
    config: AppConfig,
    shards: list[Path],
    terms: list[str],
    target_username: str | None,
    since_ts: int | None,
    until_ts: int | None,
    limit: int,
) -> list[dict[str, Any]]:
    """Scan shards without global early-stop truncation (each table ordered newest-first up to limit)."""
    terms_lower = [t.lower() for t in terms]
    md5_map = store.md5_to_username()
    hits: list[dict[str, Any]] = []

    for shard_path in shards:
        is_biz_shard = shard_path.name.startswith("biz_message_")
        with open_readonly_db(shard_path) as conn:
            name2id = store.load_name2id(conn)
            if target_username:
                tname = f"Msg_{md5_hex(target_username)}"
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (tname,),
                ).fetchone()
                tables = [tname] if exists else []
            else:
                tables = store.list_msg_tables(conn)

            for table_name in tables:
                chat_md5 = table_name[4:]
                chat_user = target_username or md5_map.get(chat_md5, f"unknown_{chat_md5[:8]}")
                _, chat_name, remark, nick = _chat_privacy_idents(store, chat_user)
                if config.privacy.is_excluded(chat_user, chat_name, remark, nick):
                    continue
                boundary = config.privacy.boundary_for(chat_user, chat_name, remark, nick)

                where_parts: list[str] = []
                params: list[Any] = []
                if since_ts is not None:
                    where_parts.append("create_time >= ?")
                    params.append(since_ts)
                if until_ts is not None:
                    where_parts.append("create_time <= ?")
                    params.append(until_ts)

                # Plain rows must satisfy ALL term LIKE filters; compressed BLOBs and voice cached rows pass to Python
                plain_and = " AND ".join("message_content LIKE ?" for _ in terms)
                comp_and = " AND ".join("compress_content LIKE ?" for _ in terms)
                where_parts.append(
                    f"(WCDB_CT_message_content = 4 OR typeof(message_content) = 'blob' "
                    f"OR (local_type = 34 AND length(packed_info_data) > 10) "
                    f"OR ({plain_and}) OR ({comp_and}))"
                )
                for t in terms:
                    params.append(f"%{t}%")
                for t in terms:
                    params.append(f"%{t}%")

                sql = (
                    f"SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                    f"message_content, compress_content, packed_info_data, WCDB_CT_message_content "
                    f"FROM {table_name} WHERE {' AND '.join(where_parts)} "
                    f"ORDER BY create_time DESC, local_id DESC"
                )
                is_group = chat_user.endswith("@chatroom")
                table_hits = 0
                for row in conn.execute(sql, params):
                    (
                        local_id,
                        server_id,
                        local_type,
                        real_sender_id,
                        create_time,
                        msg_content,
                        comp_content,
                        packed_info,
                        ct_flag,
                    ) = row
                    raw_text = decompress_content(msg_content, ct_flag)
                    if not raw_text and comp_content:
                        raw_text = decompress_content(comp_content, None)
                    cached_tr = (
                        extract_voice_cached_transcript(bytes(packed_info))
                        if int(local_type or 0) == 34 and packed_info
                        else None
                    )
                    combined = raw_text.lower()
                    if cached_tr:
                        combined = f"{combined}\n{cached_tr.lower()}"
                    if not _matches_all_terms(combined, terms_lower):
                        continue

                    parsed = parse_message(
                        local_type=int(local_type or 0),
                        content=raw_text,
                        packed_info_data=bytes(packed_info) if packed_info else None,
                        is_group=is_group,
                    )
                    sender_id = parsed.sender_from_content or name2id.get(int(real_sender_id or 0), "")
                    entry: dict[str, Any] = {
                        "chat": chat_user,
                        "chat_name": chat_name,
                        "source": "biz" if is_biz_shard else "message",
                        "local_id": int(local_id),
                        "server_id": int(server_id or 0),
                        "create_time": int(create_time or 0),
                        "time": format_timestamp(create_time),
                        "kind": parsed.kind,
                        "sender": sender_id,
                        "sender_name": store.display_name(sender_id) if sender_id else "",
                        "summary": parsed.summary,
                    }
                    if boundary:
                        entry["privacy_boundary"] = boundary
                    hits.append(entry)
                    table_hits += 1
                    # Safe per-table cap: since rows are DESC, no table can contribute more than `limit`
                    if table_hits >= limit:
                        break
    return hits


def query_search(
    store: WeChatStore,
    config: AppConfig,
    keyword: str,
    chat_query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    include_biz: bool = True,
    limit: int = 50,
    exact_chat: bool = False,
) -> dict[str, Any]:
    """Search messages via FTS5 shadow tables (+ biz shards), supporting multi-word AND with zero early-stop loss."""
    terms = _split_search_terms(keyword)
    if not terms:
        raise QueryError("Search keyword cannot be empty.")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)

    target_username: str | None = None
    if chat_query:
        target_username, _, _ = _resolve_chat_or_error(
            store, config, chat_query, exact=exact_chat, require_messages=True
        )

    hits: list[dict[str, Any]] = []
    use_fts = bool(store.inventory.fts_db and store.inventory.fts_db.is_file())

    if use_fts:
        engine = "fts5_shadow"
        hits.extend(
            _search_via_fts_shadow(store, config, terms, target_username, since_ts, until_ts, limit)
        )
    else:
        engine = "shard_scan"
        hits.extend(
            _search_shards_exhaustive(
                store,
                config,
                list(store.inventory.message_dbs),
                terms,
                target_username,
                since_ts,
                until_ts,
                limit,
            )
        )

    if include_biz and store.inventory.biz_message_dbs:
        biz_hits = _search_shards_exhaustive(
            store,
            config,
            list(store.inventory.biz_message_dbs),
            terms,
            target_username,
            since_ts,
            until_ts,
            limit,
        )
        hits.extend(biz_hits)
        if use_fts:
            engine = "fts5_shadow+biz"

    # Deduplicate by (chat, local_id, source) and sort globally newest-first
    seen: set[tuple[str, int, str]] = set()
    unique_hits: list[dict[str, Any]] = []
    hits.sort(key=lambda h: (h["create_time"], h["local_id"]), reverse=True)
    for h in hits:
        key = (h["chat"], h["local_id"], h["source"])
        if key in seen:
            continue
        seen.add(key)
        unique_hits.append(h)
        if len(unique_hits) >= limit:
            break

    return {
        "query": keyword.strip(),
        "terms": terms,
        "engine": engine,
        "include_biz": include_biz,
        "count": len(unique_hits),
        "results": unique_hits,
    }


def query_pay(
    store: WeChatStore,
    merchant: str | None = None,
    since: str | None = None,
    until: str | None = None,
    direction: str = "all",
    limit: int = 50,
) -> dict[str, Any]:
    """Query structured WeChat Pay bills from gh_3dfda90e39d6 in biz_message_*.db."""
    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    merchant_q = (merchant or "").strip().lower()

    shards = store.find_chat_shards(WECHAT_PAY_USERNAME, include_biz=True)
    if not shards:
        raise QueryError("WeChat Pay table (gh_3dfda90e39d6) not found in biz_message_*.db")

    records: list[dict[str, Any]] = []
    for shard_path, table_name in shards:
        with open_readonly_db(shard_path) as conn:
            where_parts: list[str] = []
            params: list[Any] = []
            if since_ts is not None:
                where_parts.append("create_time >= ?")
                params.append(since_ts)
            if until_ts is not None:
                where_parts.append("create_time <= ?")
                params.append(until_ts)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            sql = (
                f"SELECT local_id, server_id, create_time, message_content, compress_content, WCDB_CT_message_content "
                f"FROM {table_name} {where_sql} ORDER BY create_time DESC, local_id DESC"
            )
            for local_id, server_id, create_time, msg_content, comp_content, ct_flag in conn.execute(sql, params):
                text = decompress_content(msg_content, ct_flag)
                if not text and comp_content:
                    text = decompress_content(comp_content, None)
                rec = parse_pay_record(
                    text,
                    create_time=int(create_time or 0),
                    local_id=int(local_id),
                    server_id=int(server_id or 0),
                )
                if rec is None:
                    continue
                if direction != "all" and rec["direction"] != direction:
                    continue
                if merchant_q:
                    hay = " ".join(
                        [
                            rec["merchant"],
                            rec["title"],
                            rec["trade_desc"],
                            " ".join(f"{k} {v}" for k, v in rec["fields"].items()),
                        ]
                    ).lower()
                    if merchant_q not in hay:
                        continue
                rec["time"] = format_timestamp(rec["create_time"])
                records.append(rec)

    records.sort(key=lambda r: (r["create_time"], r["local_id"]), reverse=True)
    matched_records = records[:limit]

    expense_total = 0.0
    income_total = 0.0
    refund_total = 0.0
    by_currency: dict[str, dict[str, float]] = {}

    for rec in matched_records:
        amt = rec["amount"]
        if amt is None:
            continue
        cur = rec["currency"] or "CNY"
        bucket = by_currency.setdefault(cur, {"expense": 0.0, "income": 0.0, "refund": 0.0})
        if rec["direction"] == "expense":
            bucket["expense"] += amt
            if cur == "CNY":
                expense_total += amt
        elif rec["direction"] == "income":
            bucket["income"] += amt
            if cur == "CNY":
                income_total += amt
        elif rec["direction"] == "refund":
            bucket["refund"] += amt
            if cur == "CNY":
                refund_total += amt

    return {
        "account": WECHAT_PAY_USERNAME,
        "count": len(matched_records),
        "total_matched": len(records),
        "summary": {
            "currency": "CNY",
            "expense_total": round(expense_total, 2),
            "income_total": round(income_total, 2),
            "refund_total": round(refund_total, 2),
            "net_expense": round(expense_total - refund_total, 2),
            "by_currency": {
                cur: {k: round(v, 2) for k, v in vals.items()}
                for cur, vals in sorted(by_currency.items())
            },
        },
        "records": matched_records,
    }


def query_biz(
    store: WeChatStore,
    config: AppConfig,
    account_query: str | None = None,
    keyword: str | None = None,
    since: str | None = None,
    until: str | None = None,
    exclude_pay: bool = False,
    limit: int = 30,
) -> dict[str, Any]:
    """Query service/official account cards and articles from biz_message_*.db."""
    if not store.inventory.biz_message_dbs:
        raise QueryError(f"No biz_message_*.db shards found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    kw = (keyword or "").strip().lower()
    acct_q = (account_query or "").strip().lower()
    md5_map = store.md5_to_username()

    records: list[dict[str, Any]] = []
    for shard_path in store.inventory.biz_message_dbs:
        with open_readonly_db(shard_path) as conn:
            for table_name in store.list_msg_tables(conn):
                acct_md5 = table_name[4:]
                account = md5_map.get(acct_md5, f"biz_{acct_md5[:8]}")
                if exclude_pay and account == WECHAT_PAY_USERNAME:
                    continue
                _, acct_name, remark, nick = _chat_privacy_idents(store, account)
                if config.privacy.is_excluded(account, acct_name, remark, nick):
                    continue
                if acct_q and acct_q not in account.lower() and acct_q not in acct_name.lower():
                    continue

                where_parts: list[str] = []
                params: list[Any] = []
                if since_ts is not None:
                    where_parts.append("create_time >= ?")
                    params.append(since_ts)
                if until_ts is not None:
                    where_parts.append("create_time <= ?")
                    params.append(until_ts)
                where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
                sql = (
                    f"SELECT local_id, server_id, create_time, message_content, compress_content, WCDB_CT_message_content "
                    f"FROM {table_name} {where_sql} ORDER BY create_time DESC, local_id DESC LIMIT ?"
                )
                row_limit = limit * 3 if kw else limit
                for local_id, server_id, create_time, msg_content, comp_content, ct_flag in conn.execute(
                    sql, [*params, row_limit]
                ):
                    text = decompress_content(msg_content, ct_flag)
                    if not text and comp_content:
                        text = decompress_content(comp_content, None)
                    rec = parse_biz_record(
                        content=text,
                        account=account,
                        account_name=acct_name,
                        create_time=int(create_time or 0),
                        local_id=int(local_id),
                        server_id=int(server_id or 0),
                    )
                    if kw:
                        hay = " ".join(
                            [
                                rec.get("title", ""),
                                rec.get("summary", ""),
                                rec.get("account_name", ""),
                                " ".join(f"{k} {v}" for k, v in (rec.get("fields") or {}).items()),
                                " ".join(a.get("title", "") for a in (rec.get("articles") or [])),
                            ]
                        ).lower()
                        if kw not in hay:
                            continue
                    rec["time"] = format_timestamp(rec["create_time"])
                    records.append(rec)

    records.sort(key=lambda r: (r["create_time"], r["local_id"]), reverse=True)
    records = records[:limit]
    return {"count": len(records), "records": records}


def query_moments(
    store: WeChatStore,
    config: AppConfig,
    user_query: str | None = None,
    keyword: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Read Moments timeline posts from sns.db."""
    sns_db = store.inventory.sns_db
    if not sns_db or not sns_db.is_file():
        raise QueryError(f"sns.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    kw = (keyword or "").strip().lower()
    user_filter = (user_query or "").strip().lower()

    moments: list[dict[str, Any]] = []
    with open_readonly_db(sns_db) as conn:
        cur = conn.execute("SELECT tid, user_name, content FROM SnsTimeLine ORDER BY tid DESC")
        for tid, user_name, xml_content in cur:
            uname = str(user_name or "")
            _, dname, remark, nick = _chat_privacy_idents(store, uname)
            if config.privacy.is_excluded(uname, dname, remark, nick):
                continue
            if user_filter and user_filter not in " ".join((uname, dname, remark, nick)).lower():
                continue

            parsed = parse_moment_xml(str(xml_content or ""), int(tid), uname, dname)
            ct = parsed["create_time"]
            if until_ts is not None and ct > until_ts:
                continue
            if since_ts is not None and ct < since_ts:
                if len(moments) >= limit:
                    break
                continue

            if kw:
                hay = " ".join(
                    [
                        parsed["text"],
                        (parsed["link"] or {}).get("title", ""),
                        (parsed["link"] or {}).get("url", ""),
                        (parsed["location"] or {}).get("poi_name", ""),
                        (parsed["location"] or {}).get("city", ""),
                        (parsed["finder"] or {}).get("description", ""),
                    ]
                ).lower()
                if kw not in hay:
                    continue

            parsed["time"] = format_timestamp(ct)
            boundary = config.privacy.boundary_for(uname, dname, remark, nick)
            if boundary:
                parsed["privacy_boundary"] = boundary
            moments.append(parsed)
            if len(moments) >= limit:
                break

    return {"count": len(moments), "moments": moments}


def query_moments_interactions(
    store: WeChatStore,
    config: AppConfig,
    user_query: str | None = None,
    unread_only: bool = False,
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Read Moments likes/comments notifications from SnsMessage_tmp3 in sns.db."""
    sns_db = store.inventory.sns_db
    if not sns_db or not sns_db.is_file():
        raise QueryError(f"sns.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    user_filter = (user_query or "").strip().lower()
    kind_map = {1: "like", 2: "comment", 4: "share"}

    where_parts = ["COALESCE(del_status, 0) = 0"]
    params: list[Any] = []
    if unread_only:
        where_parts.append("is_unread = 1")
    if since_ts is not None:
        where_parts.append("create_time >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where_parts.append("create_time <= ?")
        params.append(until_ts)

    interactions: list[dict[str, Any]] = []
    with open_readonly_db(sns_db) as conn:
        sql = (
            f"SELECT local_id, create_time, type, feed_id, is_unread, from_username, from_nickname, "
            f"to_username, to_nickname, content FROM SnsMessage_tmp3 "
            f"WHERE {' AND '.join(where_parts)} ORDER BY create_time DESC, local_id DESC"
        )
        for (
            local_id,
            create_time,
            msg_type,
            feed_id,
            is_unread,
            from_user,
            from_nick,
            to_user,
            to_nick,
            content,
        ) in conn.execute(sql, params):
            fu = str(from_user or "")
            _, from_name, remark, _ = _chat_privacy_idents(store, fu)
            from_name = from_name if fu else str(from_nick or "")
            if config.privacy.is_excluded(fu, from_name, remark, str(from_nick or "")):
                continue
            if user_filter and user_filter not in " ".join((fu, from_name, str(from_nick or ""))).lower():
                continue

            tu = str(to_user or "")
            to_name = store.display_name(tu) if tu else str(to_nick or "")
            entry: dict[str, Any] = {
                "local_id": int(local_id),
                "create_time": int(create_time or 0),
                "time": format_timestamp(create_time),
                "kind": kind_map.get(int(msg_type or 0), f"type_{msg_type}"),
                "feed_id": int(feed_id or 0),
                "is_unread": bool(is_unread),
                "from_username": fu,
                "from_name": from_name,
                "to_username": tu,
                "to_name": to_name,
                "content": str(content or ""),
            }
            boundary = config.privacy.boundary_for(fu, from_name, remark, str(from_nick or ""))
            if boundary:
                entry["privacy_boundary"] = boundary
            interactions.append(entry)
            if len(interactions) >= limit:
                break

    return {"count": len(interactions), "interactions": interactions}


def query_solitaires(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Query group solitaire check-in records from solitaire.db."""
    sol_db = store.inventory.solitaire_db
    if not sol_db or not sol_db.is_file():
        raise QueryError(f"solitaire.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    chat_filter = (chat_query or "").strip().lower()
    md5_map = store.md5_to_username()

    items: list[dict[str, Any]] = []
    with open_readonly_db(sol_db) as conn:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Solitaire_%'"
            ).fetchall()
            if str(r[0]).startswith("Solitaire_")
            and not str(r[0]).startswith(("SolitaireFold_", "SolitaireValid_"))
        ]
        for table_name in tables:
            chat_md5 = table_name[len("Solitaire_") :]
            chat_user = md5_map.get(chat_md5, f"chat_{chat_md5[:8]}")
            _, chat_name, remark, nick = _chat_privacy_idents(store, chat_user)
            if config.privacy.is_excluded(chat_user, chat_name, remark, nick):
                continue
            if chat_filter and chat_filter not in " ".join((chat_user, chat_name, remark, nick)).lower():
                continue
            boundary = config.privacy.boundary_for(chat_user, chat_name, remark, nick)

            where_parts: list[str] = []
            params: list[Any] = []
            if since_ts is not None:
                where_parts.append("active_time >= ?")
                params.append(since_ts)
            if until_ts is not None:
                where_parts.append("active_time <= ?")
                params.append(until_ts)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            rows = conn.execute(
                f"SELECT header, footer, content, solitaire_string, active_time FROM {table_name} "
                f"{where_sql} ORDER BY active_time DESC",
                params,
            ).fetchall()

            for header, footer, content, sol_str, active_time in rows:
                parsed_sol = parse_solitaire_record(
                    header=str(header or ""),
                    footer=str(footer or ""),
                    content=str(content or ""),
                    solitaire_string=str(sol_str or ""),
                )
                creator_id = parsed_sol["creator"]
                parsed_items: list[dict[str, Any]] = []
                for it in parsed_sol["items"]:
                    p_id = it.get("participant") or ""
                    p_ts = int(it.get("timestamp") or 0)
                    parsed_items.append(
                        {
                            "index": it["index"],
                            "content": it["content"],
                            "participant": p_id,
                            "participant_name": store.display_name(p_id) if p_id else "",
                            "timestamp": p_ts,
                            "time": format_timestamp(p_ts),
                        }
                    )
                record: dict[str, Any] = {
                    "chat": chat_user,
                    "chat_name": chat_name,
                    "sid": parsed_sol["sid"],
                    "title": parsed_sol["title"],
                    "desc": parsed_sol["desc"],
                    "header": parsed_sol["header"],
                    "footer": parsed_sol["footer"],
                    "creator": creator_id,
                    "creator_name": store.display_name(creator_id) if creator_id else "",
                    "item_count": len(parsed_items),
                    "items": parsed_items,
                    "entries": parsed_sol["entries"],
                    "active_time": int(active_time or 0),
                    "time": format_timestamp(active_time),
                }
                if boundary:
                    record["privacy_boundary"] = boundary
                items.append(record)

    items.sort(key=lambda x: x["active_time"], reverse=True)
    items = items[:limit]
    return {"count": len(items), "solitaires": items}


def query_friend_requests(
    store: WeChatStore,
    config: AppConfig,
    direction: str = "all",
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Query friend verification requests from general.db FMessageTable."""
    gen_db = store.inventory.general_db
    if not gen_db or not gen_db.is_file():
        raise QueryError(f"general.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)

    where_parts: list[str] = []
    params: list[Any] = []
    if direction == "incoming":
        where_parts.append("is_sender_ = 0")
    elif direction == "outgoing":
        where_parts.append("is_sender_ = 1")
    if since_ts is not None:
        where_parts.append("timestamp_ >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where_parts.append("timestamp_ <= ?")
        params.append(until_ts)
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    requests: list[dict[str, Any]] = []
    with open_readonly_db(gen_db, raw_text=True) as conn:
        sql = (
            f"SELECT user_name_, type_, timestamp_, content_, is_sender_, scene_, "
            f"fmessage_detail_buf_, remark_ FROM FMessageTable {where_sql} "
            f"ORDER BY timestamp_ DESC"
        )
        for row in conn.execute(sql, params):
            uname = decode_bytes_safe(row[0])
            remark = decode_bytes_safe(row[7])
            _, dname, c_remark, nick = _chat_privacy_idents(store, uname)
            if config.privacy.is_excluded(uname, dname, remark, c_remark, nick):
                continue

            msg_type = int(row[1] or 0)
            ts = int(row[2] or 0)
            content = decode_bytes_safe(row[3])
            is_sender = bool(row[4])
            scene = int(row[5] or 0)
            detail_blob = bytes(row[6]) if row[6] else b""
            history = parse_fmessage_detail(detail_blob)
            for item in history:
                item["time"] = format_timestamp(item["timestamp"])

            entry: dict[str, Any] = {
                "username": uname,
                "display_name": remark or dname,
                "remark": remark,
                "direction": "outgoing" if is_sender else "incoming",
                "type": msg_type,
                "scene": scene,
                "scene_label": FRIEND_SCENE_MAP.get(scene, f"scene_{scene}"),
                "timestamp": ts,
                "time": format_timestamp(ts),
                "content": content,
                "history": history,
            }
            boundary = config.privacy.boundary_for(uname, dname, remark, c_remark, nick)
            if boundary:
                entry["privacy_boundary"] = boundary
            requests.append(entry)
            if len(requests) >= limit:
                break

    return {"count": len(requests), "requests": requests}


def query_favorites(
    store: WeChatStore,
    config: AppConfig,
    query: str | None = None,
    fav_type: str | None = None,
    tag: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Query saved favorites from favorite.db with tag association and privacy filtering."""
    fav_db = store.inventory.favorite_db
    if not fav_db or not fav_db.is_file():
        raise QueryError(f"favorite.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    kw_terms = [t.lower() for t in _split_search_terms(query or "")]
    type_filter = (fav_type or "").strip().lower()
    tag_filter = (tag or "").strip().lower()

    items: list[dict[str, Any]] = []
    with open_readonly_db(fav_db) as conn:
        # Load tag mappings if tables exist
        tag_names: dict[int, str] = {}
        fav_tags: dict[int, list[str]] = {}
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fav_tag_db_item'"
        ).fetchone():
            for tid, tname in conn.execute("SELECT local_id, name FROM fav_tag_db_item").fetchall():
                if tname:
                    tag_names[int(tid)] = str(tname)
        if tag_names and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fav_bind_tag_db_item'"
        ).fetchone():
            for t_lid, f_lid in conn.execute(
                "SELECT tag_local_id, fav_local_id FROM fav_bind_tag_db_item"
            ).fetchall():
                tname = tag_names.get(int(t_lid))
                if tname:
                    fav_tags.setdefault(int(f_lid), []).append(tname)

        where_parts: list[str] = []
        params: list[Any] = []
        if since_ts is not None:
            where_parts.append("update_time >= ?")
            params.append(since_ts)
        if until_ts is not None:
            where_parts.append("update_time <= ?")
            params.append(until_ts)
        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

        sql = (
            f"SELECT local_id, type, update_time, content, fromusr, realchatname "
            f"FROM fav_db_item {where_sql} ORDER BY update_time DESC, local_id DESC"
        )
        for local_id, ftype, utime, content, fromusr, realchat in conn.execute(sql, params):
            lid = int(local_id)
            item_tags = fav_tags.get(lid, [])
            parsed = parse_favorite_item(
                local_id=lid,
                fav_type=int(ftype or 0),
                update_time=int(utime or 0),
                xml_content=str(content or ""),
                from_user=str(fromusr or ""),
                real_chat=str(realchat or ""),
                tags=item_tags,
            )

            # Privacy filter on source user and chat
            src_u = parsed["from_user"]
            src_c = parsed["real_chat"]
            if src_u:
                idents_u = _chat_privacy_idents(store, src_u)
                if config.privacy.is_excluded(*idents_u):
                    continue
            if src_c:
                idents_c = _chat_privacy_idents(store, src_c)
                if config.privacy.is_excluded(*idents_c):
                    continue

            if type_filter and parsed["type"].lower() != type_filter and str(parsed["type_code"]) != type_filter:
                continue
            if tag_filter and not any(tag_filter in t.lower() for t in item_tags):
                continue
            if kw_terms:
                hay = " ".join(
                    [
                        parsed["title"],
                        parsed["summary"],
                        parsed["url"],
                        str(parsed["extra"].get("note_text", "")),
                        str(parsed["extra"].get("filename", "")),
                        " ".join(item_tags),
                    ]
                ).lower()
                if not _matches_all_terms(hay, kw_terms):
                    continue

            parsed["time"] = format_timestamp(parsed["update_time"])
            parsed["from_name"] = store.display_name(src_u) if src_u else ""
            parsed["chat_name"] = store.display_name(src_c) if src_c else ""
            boundary = None
            if src_c:
                boundary = config.privacy.boundary_for(*_chat_privacy_idents(store, src_c))
            if not boundary and src_u:
                boundary = config.privacy.boundary_for(*_chat_privacy_idents(store, src_u))
            if boundary:
                parsed["privacy_boundary"] = boundary

            items.append(parsed)
            if len(items) >= limit:
                break

    return {"count": len(items), "favorites": items}


def _load_hardlink_dir2id(conn: sqlite3.Connection) -> dict[int, str]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dir2id'"
    ).fetchone()
    if not exists:
        return {}
    return {
        int(rowid): str(uname)
        for rowid, uname in conn.execute("SELECT rowid, username FROM dir2id").fetchall()
        if uname
    }


def _resolve_hardlink_file_path(account_dir: Path | None, p1: str, p2: str, fname: str) -> Path | None:
    if not account_dir:
        return None
    for cand in (
        account_dir / "msg" / "file" / p1 / fname,
        account_dir / "msg" / "file" / p2 / fname,
        account_dir / "msg" / "file" / p1 / p2 / fname,
    ):
        if cand.is_file():
            return cand
    return None


def _resolve_hardlink_image_path(account_dir: Path | None, p1: str, p2: str, fname: str) -> Path | None:
    if not account_dir:
        return None
    for cand in (
        account_dir / "msg" / "attach" / p1 / p2 / "Img" / fname,
        account_dir / "msg" / "attach" / p1 / p2 / fname,
        account_dir / "msg" / "attach" / p2 / p1 / "Img" / fname,
    ):
        if cand.is_file():
            return cand
    return None


def query_media_files(
    store: WeChatStore,
    config: AppConfig,
    query: str | None = None,
    ext: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Search indexed chat files in hardlink.db and locate them under msg/file/."""
    hl_db = store.inventory.hardlink_db
    if not hl_db or not hl_db.is_file():
        raise QueryError(f"hardlink.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    ql = (query or "").strip().lower()
    ext_clean = (ext or "").strip().lower().lstrip(".")

    where_parts: list[str] = []
    params: list[Any] = []
    if since_ts is not None:
        where_parts.append("modify_time >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where_parts.append("modify_time <= ?")
        params.append(until_ts)
    if ql:
        where_parts.append("LOWER(file_name) LIKE ?")
        params.append(f"%{ql}%")
    if ext_clean:
        where_parts.append("LOWER(file_name) LIKE ?")
        params.append(f"%.{ext_clean}")
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    files: list[dict[str, Any]] = []
    with open_readonly_db(hl_db) as conn:
        d2i = _load_hardlink_dir2id(conn)
        sql = (
            f"SELECT _rowid_, md5, file_name, file_size, modify_time, dir1, dir2 "
            f"FROM file_hardlink_info_v4 {where_sql} ORDER BY modify_time DESC LIMIT ?"
        )
        for rowid, md5_val, fname, fsize, mtime, d1, d2 in conn.execute(sql, [*params, limit]).fetchall():
            p1 = d2i.get(int(d1 or 0), "")
            p2 = d2i.get(int(d2 or 0), "")
            resolved = _resolve_hardlink_file_path(config.account_dir, p1, p2, str(fname or ""))
            files.append(
                {
                    "rowid": int(rowid),
                    "md5": str(md5_val or ""),
                    "file_name": str(fname or ""),
                    "size_bytes": int(fsize or 0),
                    "size_human": format_bytes(int(fsize or 0)),
                    "modify_time": int(mtime or 0),
                    "time": format_timestamp(mtime),
                    "dir1": p1,
                    "path": str(resolved) if resolved else None,
                    "exists": resolved is not None,
                }
            )
    return {"count": len(files), "files": files}


def query_media_images(
    store: WeChatStore,
    config: AppConfig,
    query: str | None = None,
    chat_query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Search indexed chat images in hardlink.db and locate encrypted .dat paths."""
    hl_db = store.inventory.hardlink_db
    if not hl_db or not hl_db.is_file():
        raise QueryError(f"hardlink.db not found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    ql = (query or "").strip().lower()
    target_md5: str | None = None
    if chat_query:
        chat_user, _, _ = _resolve_chat_or_error(store, config, chat_query, require_messages=False)
        target_md5 = md5_hex(chat_user)

    md5_map = store.md5_to_username()
    where_parts: list[str] = []
    params: list[Any] = []
    if since_ts is not None:
        where_parts.append("modify_time >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where_parts.append("modify_time <= ?")
        params.append(until_ts)
    if ql:
        where_parts.append("(LOWER(file_name) LIKE ? OR LOWER(md5) LIKE ?)")
        params.extend([f"%{ql}%", f"%{ql}%"])
    where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""

    images: list[dict[str, Any]] = []
    with open_readonly_db(hl_db) as conn:
        d2i = _load_hardlink_dir2id(conn)
        sql = (
            f"SELECT _rowid_, md5, file_name, file_size, modify_time, dir1, dir2 "
            f"FROM image_hardlink_info_v4 {where_sql} ORDER BY modify_time DESC"
        )
        for rowid, md5_val, fname, fsize, mtime, d1, d2 in conn.execute(sql, params):
            p1 = d2i.get(int(d1 or 0), "")
            p2 = d2i.get(int(d2 or 0), "")
            if target_md5 and p1 != target_md5:
                continue
            chat_user = md5_map.get(p1, "")
            chat_name = store.display_name(chat_user) if chat_user else ""
            if chat_user and config.privacy.is_excluded(*_chat_privacy_idents(store, chat_user)):
                continue
            boundary = (
                config.privacy.boundary_for(*_chat_privacy_idents(store, chat_user))
                if chat_user
                else None
            )
            resolved = _resolve_hardlink_image_path(config.account_dir, p1, p2, str(fname or ""))
            entry: dict[str, Any] = {
                "rowid": int(rowid),
                "md5": str(md5_val or ""),
                "file_name": str(fname or ""),
                "size_bytes": int(fsize or 0),
                "size_human": format_bytes(int(fsize or 0)),
                "modify_time": int(mtime or 0),
                "time": format_timestamp(mtime),
                "chat": chat_user,
                "chat_name": chat_name,
                "path": str(resolved) if resolved else None,
                "exists": resolved is not None,
            }
            if boundary:
                entry["privacy_boundary"] = boundary
            images.append(entry)
            if len(images) >= limit:
                break

    return {"count": len(images), "images": images}


def query_media_export(
    store: WeChatStore,
    config: AppConfig,
    target: str,
    output_path: Path,
    kind: str = "auto",
) -> dict[str, Any]:
    """Export a chat file or decrypt a V4 .dat image to output_path."""
    src_path: Path | None = None
    resolved_kind = kind

    direct = Path(target).expanduser()
    if direct.is_file():
        src_path = direct
        if resolved_kind == "auto":
            resolved_kind = "image" if direct.suffix.lower() == ".dat" else "file"
    else:
        hl_db = store.inventory.hardlink_db
        if not hl_db or not hl_db.is_file():
            raise QueryError(f"Target path not found and hardlink.db unavailable: {target!r}")
        md5_map = store.md5_to_username()
        with open_readonly_db(hl_db) as conn:
            d2i = _load_hardlink_dir2id(conn)
            search_order = (
                ("image", "file") if kind == "auto" else (kind,)
            )
            for tbl_kind in search_order:
                tbl = "image_hardlink_info_v4" if tbl_kind == "image" else "file_hardlink_info_v4"
                if target.isdigit():
                    row = conn.execute(
                        f"SELECT file_name, dir1, dir2 FROM {tbl} WHERE _rowid_ = ? LIMIT 1",
                        (int(target),),
                    ).fetchone()
                else:
                    row = conn.execute(
                        f"SELECT file_name, dir1, dir2 FROM {tbl} WHERE md5 = ? OR file_name = ? LIMIT 1",
                        (target, target),
                    ).fetchone()
                if not row:
                    continue
                fname, d1, d2 = str(row[0] or ""), int(row[1] or 0), int(row[2] or 0)
                p1, p2 = d2i.get(d1, ""), d2i.get(d2, "")
                if tbl_kind == "image":
                    chat_user = md5_map.get(p1, "")
                    if chat_user and config.privacy.is_excluded(*_chat_privacy_idents(store, chat_user)):
                        raise PrivacyBlockedError(f"Media belongs to excluded chat {chat_user!r}.")
                    cand = _resolve_hardlink_image_path(config.account_dir, p1, p2, fname)
                else:
                    cand = _resolve_hardlink_file_path(config.account_dir, p1, p2, fname)
                if cand is not None:
                    src_path = cand
                    resolved_kind = tbl_kind
                    break

    if src_path is None or not src_path.is_file():
        raise QueryError(f"Media file not found locally for target: {target!r}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if resolved_kind == "image" or src_path.suffix.lower() == ".dat":
        aes_key: bytes | None = None
        xor_key: int | None = None
        if config.keys_path and config.keys_path.is_file():
            try:
                bundle = load_keys_file(config.keys_path)
                aes_key = bundle.image_aes_key
                xor_key = bundle.image_xor_key
            except SyncError:
                pass
        plain, ext, cipher = decrypt_wechat_dat(src_path.read_bytes(), aes_key=aes_key, xor_key=xor_key)
        final_out = output_path if output_path.suffix else output_path.with_suffix(ext)
        final_out.write_bytes(plain)
        return {
            "kind": "image",
            "cipher": cipher,
            "extension": ext,
            "output_path": str(final_out),
            "bytes_written": len(plain),
        }

    shutil.copy2(src_path, output_path)
    return {
        "kind": "file",
        "cipher": "none",
        "extension": src_path.suffix.lower(),
        "output_path": str(output_path),
        "bytes_written": output_path.stat().st_size,
    }


def _batch_find_cached_voice_transcripts(
    store: WeChatStore,
    lookups: dict[str, list[tuple[int, int]]],
) -> dict[tuple[str, int, int], str]:
    """Batch-query cached voice transcripts per chat (one query per shard instead of N*shards)."""
    result: dict[tuple[str, int, int], str] = {}
    for chat_user, id_pairs in lookups.items():
        if not chat_user or not id_pairs:
            continue
        shards = store.find_chat_shards(chat_user, include_biz=False)
        if not shards:
            continue
        svr_ids = sorted({sid for _, sid in id_pairs if sid > 0})
        loc_ids = sorted({lid for lid, _ in id_pairs if lid > 0})
        conds: list[str] = []
        params: list[Any] = []
        if svr_ids:
            conds.append(f"server_id IN ({','.join('?' for _ in svr_ids)})")
            params.extend(svr_ids)
        if loc_ids:
            conds.append(f"local_id IN ({','.join('?' for _ in loc_ids)})")
            params.extend(loc_ids)
        if not conds:
            continue
        where_sql = " OR ".join(conds)

        by_svr: dict[int, str] = {}
        by_loc: dict[int, str] = {}
        for shard_path, table_name in shards:
            with open_readonly_db(shard_path) as conn:
                rows = conn.execute(
                    f"SELECT local_id, server_id, packed_info_data FROM {table_name} "
                    f"WHERE ({where_sql}) AND length(packed_info_data) > 10",
                    params,
                ).fetchall()
                for lid, sid, packed in rows:
                    if not packed:
                        continue
                    tr = extract_voice_cached_transcript(bytes(packed))
                    if tr:
                        if sid:
                            by_svr[int(sid)] = tr
                        if lid:
                            by_loc[int(lid)] = tr

        for lid, sid in id_pairs:
            tr = by_svr.get(sid) or by_loc.get(lid)
            if tr:
                result[(chat_user, lid, sid)] = tr
    return result


def _find_cached_voice_transcript(
    store: WeChatStore,
    chat_user: str,
    local_id: int,
    svr_id: int,
) -> str | None:
    res = _batch_find_cached_voice_transcripts(store, {chat_user: [(local_id, svr_id)]})
    return res.get((chat_user, local_id, svr_id))


def _locate_voice_row(
    store: WeChatStore,
    config: AppConfig,
    voice_id: str,
) -> dict[str, Any]:
    if not store.inventory.media_dbs:
        raise QueryError(f"No media_*.db shards found under {store.db_dir}")

    try:
        vid = int(voice_id)
    except ValueError as exc:
        raise QueryError(f"voice_id must be an integer svr_id or local_id, got {voice_id!r}") from exc

    for shard_path in store.inventory.media_dbs:
        with open_readonly_db(shard_path) as conn:
            name2id = store.load_name2id(conn)
            row = conn.execute(
                """
                SELECT chat_name_id, create_time, local_id, svr_id, voice_data
                FROM VoiceInfo
                WHERE svr_id = ? OR local_id = ?
                ORDER BY create_time DESC LIMIT 1
                """,
                (vid, vid),
            ).fetchone()
            if not row:
                continue
            chat_name_id, create_time, local_id, svr_id, voice_data = row
            chat_user = name2id.get(int(chat_name_id or 0), "")
            _, chat_name, remark, nick = _chat_privacy_idents(store, chat_user)
            if config.privacy.is_excluded(chat_user, chat_name, remark, nick):
                raise PrivacyBlockedError(f"Voice message belongs to excluded chat {chat_user!r}.")
            blob = bytes(voice_data) if voice_data else b""
            return {
                "voice_id": int(svr_id or local_id),
                "svr_id": int(svr_id or 0),
                "local_id": int(local_id or 0),
                "chat": chat_user,
                "chat_name": chat_name,
                "create_time": int(create_time or 0),
                "time": format_timestamp(create_time),
                "format": detect_voice_format(blob),
                "size_bytes": len(blob),
                "voice_data": blob,
                "shard": shard_path.name,
            }
    raise QueryError(f"Voice message not found for id={voice_id}")


def query_voice_list(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """List voice blobs stored in media_*.db shards with batched transcript cache lookup."""
    if not store.inventory.media_dbs:
        raise QueryError(f"No media_*.db shards found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    target_chat: str | None = None
    if chat_query:
        target_chat, _, _ = _resolve_chat_or_error(store, config, chat_query, require_messages=False)

    voices: list[dict[str, Any]] = []
    for shard_path in store.inventory.media_dbs:
        with open_readonly_db(shard_path) as conn:
            name2id = store.load_name2id(conn)
            where_parts: list[str] = []
            params: list[Any] = []
            if target_chat:
                matching_ids = [rid for rid, uname in name2id.items() if uname == target_chat]
                if not matching_ids:
                    continue
                placeholders = ",".join("?" for _ in matching_ids)
                where_parts.append(f"chat_name_id IN ({placeholders})")
                params.extend(matching_ids)
            if since_ts is not None:
                where_parts.append("create_time >= ?")
                params.append(since_ts)
            if until_ts is not None:
                where_parts.append("create_time <= ?")
                params.append(until_ts)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            # VoiceInfo lacks a standalone create_time index; ORDER BY rowid DESC is ~3000x faster
            # when no specific chat filter is active (uses composite index when chat_name_id is filtered).
            order_sql = (
                "ORDER BY create_time DESC, local_id DESC"
                if target_chat
                else "ORDER BY rowid DESC"
            )
            sql = (
                f"SELECT chat_name_id, create_time, local_id, svr_id, "
                f"length(voice_data), substr(voice_data, 1, 16) "
                f"FROM VoiceInfo {where_sql} {order_sql}"
            )
            for chat_name_id, create_time, local_id, svr_id, size_bytes, head in conn.execute(sql, params):
                chat_user = name2id.get(int(chat_name_id or 0), "")
                _, chat_name, remark, nick = _chat_privacy_idents(store, chat_user)
                if config.privacy.is_excluded(chat_user, chat_name, remark, nick):
                    continue
                boundary = config.privacy.boundary_for(chat_user, chat_name, remark, nick)
                head_bytes = bytes(head) if head else b""
                entry: dict[str, Any] = {
                    "voice_id": int(svr_id or local_id),
                    "svr_id": int(svr_id or 0),
                    "local_id": int(local_id or 0),
                    "chat": chat_user,
                    "chat_name": chat_name,
                    "create_time": int(create_time or 0),
                    "time": format_timestamp(create_time),
                    "format": detect_voice_format(head_bytes),
                    "size_bytes": int(size_bytes or 0),
                    "cached_transcript": None,
                }
                if boundary:
                    entry["privacy_boundary"] = boundary
                voices.append(entry)
                if len(voices) >= limit:
                    break

    voices.sort(key=lambda v: (v["create_time"], v["local_id"]), reverse=True)
    voices = voices[:limit]

    # Single batched lookup for cached transcripts across involved chats
    lookups: dict[str, list[tuple[int, int]]] = {}
    for v in voices:
        if v["chat"]:
            lookups.setdefault(v["chat"], []).append((v["local_id"], v["svr_id"]))
    cached_map = _batch_find_cached_voice_transcripts(store, lookups)
    for v in voices:
        v["cached_transcript"] = cached_map.get((v["chat"], v["local_id"], v["svr_id"]))

    return {"count": len(voices), "voices": voices}


def query_voice_extract(
    store: WeChatStore,
    config: AppConfig,
    voice_id: str,
    output_path: Path,
    raw: bool = False,
) -> dict[str, Any]:
    """Extract a voice blob from media_*.db as raw bytes or decoded 16kHz mono WAV."""
    rec = _locate_voice_row(store, config, voice_id)
    blob: bytes = rec["voice_data"]
    if raw:
        payload = blob
        out_format = rec["format"]
    else:
        payload, out_format = decode_voice_to_wav(blob, sample_rate=16000)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return {
        "voice_id": rec["voice_id"],
        "chat": rec["chat"],
        "chat_name": rec["chat_name"],
        "time": rec["time"],
        "format": out_format,
        "decoded_wav": not raw,
        "output_path": str(output_path),
        "bytes_written": len(payload),
    }


def query_voice_transcribe(
    store: WeChatStore,
    config: AppConfig,
    voice_id: str,
    language: str = "zh",
    force: bool = False,
) -> dict[str, Any]:
    """Return cached voice-to-text transcript or run offline whisper.cpp transcription."""
    rec = _locate_voice_row(store, config, voice_id)
    if not force and rec["chat"]:
        cached = _find_cached_voice_transcript(store, rec["chat"], rec["local_id"], rec["svr_id"])
        if cached:
            return {
                "voice_id": rec["voice_id"],
                "chat": rec["chat"],
                "chat_name": rec["chat_name"],
                "time": rec["time"],
                "format": rec["format"],
                "source": "wechat_cache",
                "transcript": cached,
            }

    res = transcribe_voice_blob(
        data=rec["voice_data"],
        whisper_bin=config.whisper_bin,
        model_path=config.whisper_model,
        language=language,
    )
    return {
        "voice_id": rec["voice_id"],
        "chat": rec["chat"],
        "chat_name": rec["chat_name"],
        "time": rec["time"],
        "format": res["format"],
        "source": "whisper.cpp",
        "transcript": res["transcript"],
    }
