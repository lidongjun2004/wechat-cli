"""High-level read-only query services for all wechat-cli subcommands."""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
from pathlib import Path
from typing import Any

from .config import AppConfig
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
    parse_biz_record,
    parse_fmessage_detail,
    parse_message,
    parse_moment_xml,
    parse_pay_record,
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

    # Date only: YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed = dt.datetime.strptime(raw, "%Y-%m-%d")
        if is_end:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        return int(parsed.timestamp())

    # ISO datetime (with space or T)
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return int(parsed.timestamp())
    except ValueError as exc:
        raise QueryError(f"Unsupported time format: {value!r}") from exc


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
    """Inspect database shard integrity, voice dependencies, and privacy config."""
    inv = store.inventory
    db_report: dict[str, Any] = {
        "message_shards": [_check_db_file(p) for p in inv.message_dbs],
        "biz_message_shards": [_check_db_file(p) for p in inv.biz_message_dbs],
        "media_shards": [_check_db_file(p) for p in inv.media_dbs],
        "contact.db": _check_db_file(inv.contact_db),
        "session.db": _check_db_file(inv.session_db),
        "sns.db": _check_db_file(inv.sns_db),
        "solitaire.db": _check_db_file(inv.solitaire_db),
        "general.db": _check_db_file(inv.general_db),
        "favorite.db": _check_db_file(inv.favorite_db),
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

    return {
        "ok": core_ok,
        "db_dir": str(inv.db_dir),
        "db_dir_exists": inv.db_dir.is_dir(),
        "databases": db_report,
        "voice": {
            "libopus": libopus,
            "pilk": pilk_ok,
            "whisper_bin": whisper_bin,
            "whisper_model": whisper_model,
            "opus_ready": bool(libopus),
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

    contacts = store.contacts()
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

        contact = contacts.get(uname)
        display_name = store.display_name(uname)
        remark = contact.remark if contact else ""
        nick_name = contact.nick_name if contact else ""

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


def _resolve_chat_or_error(store: WeChatStore, config: AppConfig, chat_query: str) -> tuple[str, str, str | None]:
    username = store.resolve_chat(chat_query)
    if not username:
        if config.privacy.is_excluded(chat_query):
            raise PrivacyBlockedError(f"Chat {chat_query!r} is excluded by privacy config.")
        raise QueryError(f"Chat not found: {chat_query!r}")
    contact = store.contacts().get(username)
    display_name = store.display_name(username)
    remark = contact.remark if contact else ""
    nick_name = contact.nick_name if contact else ""
    if config.privacy.is_excluded(username, display_name, remark, nick_name, chat_query):
        raise PrivacyBlockedError(f"Chat {username!r} is excluded by privacy config.")
    boundary = config.privacy.boundary_for(username, display_name, remark, nick_name)
    return username, display_name, boundary


def query_messages(
    store: WeChatStore,
    config: AppConfig,
    chat_query: str,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    desc: bool = False,
) -> dict[str, Any]:
    """Read messages for a single chat across message_*.db and biz_message_*.db shards."""
    username, display_name, boundary = _resolve_chat_or_error(store, config, chat_query)
    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)

    shards = store.find_chat_shards(username, include_biz=True)
    if not shards:
        raise QueryError(f"No message table found for chat {display_name} ({username})")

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
            rows = conn.execute(sql, [*params, limit]).fetchall()

            for (
                local_id,
                server_id,
                local_type,
                real_sender_id,
                create_time,
                msg_content,
                comp_content,
                packed_info,
                ct_flag,
            ) in rows:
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
                collected.append(
                    {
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
                )

    collected.sort(key=lambda m: (m["create_time"], m["local_id"]), reverse=True)
    collected = collected[:limit]
    if not desc:
        collected.reverse()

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


def query_search(
    store: WeChatStore,
    config: AppConfig,
    keyword: str,
    chat_query: str | None = None,
    since: str | None = None,
    until: str | None = None,
    include_biz: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """Search messages across message_*.db and biz_message_*.db shards (plain & zstd rows)."""
    kw = keyword.strip()
    if not kw:
        raise QueryError("Search keyword cannot be empty.")
    kw_lower = kw.lower()
    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)

    target_username: str | None = None
    if chat_query:
        target_username, _, _ = _resolve_chat_or_error(store, config, chat_query)

    md5_map = store.md5_to_username()
    contacts = store.contacts()
    shards = list(store.inventory.message_dbs)
    if include_biz:
        shards.extend(store.inventory.biz_message_dbs)

    hits: list[dict[str, Any]] = []
    # Collect slightly more than limit across shards before final global time sort
    per_scan_cap = max(limit * 4, 200)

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
                contact = contacts.get(chat_user)
                chat_name = store.display_name(chat_user)
                remark = contact.remark if contact else ""
                nick_name = contact.nick_name if contact else ""

                if config.privacy.is_excluded(chat_user, chat_name, remark, nick_name):
                    continue
                boundary = config.privacy.boundary_for(chat_user, chat_name, remark, nick_name)

                where_parts: list[str] = []
                params: list[Any] = []
                if since_ts is not None:
                    where_parts.append("create_time >= ?")
                    params.append(since_ts)
                if until_ts is not None:
                    where_parts.append("create_time <= ?")
                    params.append(until_ts)

                # SQL pre-filter: match plain text via LIKE, OR pass compressed BLOB rows (WCDB_CT=4)
                # so rich messages & biz template cards compressed with zstd are never missed.
                where_parts.append(
                    "(WCDB_CT_message_content = 4 OR typeof(message_content) = 'blob' "
                    "OR (local_type = 34 AND length(packed_info_data) > 10) "
                    "OR message_content LIKE ? OR compress_content LIKE ?)"
                )
                like_pat = f"%{kw}%"
                params.extend([like_pat, like_pat])

                sql = (
                    f"SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                    f"message_content, compress_content, packed_info_data, WCDB_CT_message_content "
                    f"FROM {table_name} WHERE {' AND '.join(where_parts)} "
                    f"ORDER BY create_time DESC, local_id DESC"
                )
                is_group = chat_user.endswith("@chatroom")
                cur = conn.execute(sql, params)
                for (
                    local_id,
                    server_id,
                    local_type,
                    real_sender_id,
                    create_time,
                    msg_content,
                    comp_content,
                    packed_info,
                    ct_flag,
                ) in cur:
                    raw_text = decompress_content(msg_content, ct_flag)
                    if not raw_text and comp_content:
                        raw_text = decompress_content(comp_content, None)
                    cached_tr = (
                        extract_voice_cached_transcript(bytes(packed_info))
                        if int(local_type or 0) == 34 and packed_info
                        else None
                    )
                    if kw_lower not in raw_text.lower() and (
                        not cached_tr or kw_lower not in cached_tr.lower()
                    ):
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
                    if len(hits) >= per_scan_cap:
                        break
                if len(hits) >= per_scan_cap:
                    break

    hits.sort(key=lambda h: (h["create_time"], h["local_id"]), reverse=True)
    hits = hits[:limit]
    return {"query": kw, "include_biz": include_biz, "count": len(hits), "results": hits}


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
                acct_name = store.display_name(account)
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
    contacts = store.contacts()

    moments: list[dict[str, Any]] = []
    with open_readonly_db(sns_db) as conn:
        cur = conn.execute("SELECT tid, user_name, content FROM SnsTimeLine ORDER BY tid DESC")
        for tid, user_name, xml_content in cur:
            uname = str(user_name or "")
            contact = contacts.get(uname)
            dname = store.display_name(uname)
            remark = contact.remark if contact else ""
            nick = contact.nick_name if contact else ""
            if config.privacy.is_excluded(uname, dname, remark, nick):
                continue
            if user_filter and user_filter not in " ".join((uname, dname, remark, nick)).lower():
                continue

            parsed = parse_moment_xml(str(xml_content or ""), int(tid), uname, dname)
            ct = parsed["create_time"]
            if until_ts is not None and ct > until_ts:
                continue
            if since_ts is not None and ct < since_ts:
                # SnsTimeLine is ordered roughly newest-first by tid, but allow small out-of-order gaps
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
    contacts = store.contacts()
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
            contact = contacts.get(fu)
            from_name = store.display_name(fu) if fu else str(from_nick or "")
            remark = contact.remark if contact else ""
            if config.privacy.is_excluded(fu, from_name, remark, str(from_nick or "")):
                continue
            if user_filter and user_filter not in " ".join((fu, from_name, str(from_nick or ""))).lower():
                continue

            tu = str(to_user or "")
            to_name = store.display_name(tu) if tu else str(to_nick or "")
            interactions.append(
                {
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
            )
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
    contacts = store.contacts()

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
            contact = contacts.get(chat_user)
            chat_name = store.display_name(chat_user)
            remark = contact.remark if contact else ""
            nick = contact.nick_name if contact else ""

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
                raw_text = str(sol_str or content or "").strip()
                entries = [line.strip() for line in raw_text.splitlines() if line.strip()]
                record: dict[str, Any] = {
                    "chat": chat_user,
                    "chat_name": chat_name,
                    "header": str(header or "").strip(),
                    "footer": str(footer or "").strip(),
                    "entries": entries,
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
    # raw_text=True avoids sqlite3 UTF-8 decode crash on binary protobuf in fmessage_detail_buf_
    with open_readonly_db(gen_db, raw_text=True) as conn:
        sql = (
            f"SELECT user_name_, type_, timestamp_, content_, is_sender_, scene_, "
            f"fmessage_detail_buf_, remark_ FROM FMessageTable {where_sql} "
            f"ORDER BY timestamp_ DESC LIMIT ?"
        )
        for row in conn.execute(sql, [*params, limit]).fetchall():
            uname = decode_bytes_safe(row[0])
            msg_type = int(row[1] or 0)
            ts = int(row[2] or 0)
            content = decode_bytes_safe(row[3])
            is_sender = bool(row[4])
            scene = int(row[5] or 0)
            detail_blob = bytes(row[6]) if row[6] else b""
            remark = decode_bytes_safe(row[7])
            history = parse_fmessage_detail(detail_blob)
            for item in history:
                item["time"] = format_timestamp(item["timestamp"])
            requests.append(
                {
                    "username": uname,
                    "display_name": remark or store.display_name(uname),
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
            )

    return {"count": len(requests), "requests": requests}


def _find_cached_voice_transcript(
    store: WeChatStore,
    chat_user: str,
    local_id: int,
    svr_id: int,
) -> str | None:
    shards = store.find_chat_shards(chat_user, include_biz=False)
    for shard_path, table_name in shards:
        with open_readonly_db(shard_path) as conn:
            row = conn.execute(
                f"SELECT packed_info_data FROM {table_name} WHERE server_id = ? OR local_id = ? LIMIT 1",
                (svr_id, local_id),
            ).fetchone()
            if row and row[0]:
                return extract_voice_cached_transcript(bytes(row[0]))
    return None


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

    contacts = store.contacts()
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
            contact = contacts.get(chat_user)
            chat_name = store.display_name(chat_user)
            remark = contact.remark if contact else ""
            nick = contact.nick_name if contact else ""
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
    """List voice blobs stored in media_*.db shards."""
    if not store.inventory.media_dbs:
        raise QueryError(f"No media_*.db shards found under {store.db_dir}")

    since_ts = parse_time_bound(since, is_end=False)
    until_ts = parse_time_bound(until, is_end=True)
    target_chat: str | None = None
    if chat_query:
        target_chat, _, _ = _resolve_chat_or_error(store, config, chat_query)

    contacts = store.contacts()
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
            sql = (
                f"SELECT chat_name_id, create_time, local_id, svr_id, "
                f"length(voice_data), substr(voice_data, 1, 16) "
                f"FROM VoiceInfo {where_sql} ORDER BY create_time DESC, local_id DESC"
            )
            for chat_name_id, create_time, local_id, svr_id, size_bytes, head in conn.execute(sql, params):
                chat_user = name2id.get(int(chat_name_id or 0), "")
                contact = contacts.get(chat_user)
                chat_name = store.display_name(chat_user)
                remark = contact.remark if contact else ""
                nick = contact.nick_name if contact else ""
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
                    "cached_transcript": _find_cached_voice_transcript(
                        store, chat_user, int(local_id or 0), int(svr_id or 0)
                    )
                    if chat_user
                    else None,
                }
                if boundary:
                    entry["privacy_boundary"] = boundary
                voices.append(entry)
                if len(voices) >= limit:
                    break

    voices.sort(key=lambda v: (v["create_time"], v["local_id"]), reverse=True)
    voices = voices[:limit]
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
