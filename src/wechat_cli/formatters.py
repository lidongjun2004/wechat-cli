"""Clean Markdown / terminal and JSON formatters for wechat-cli."""

from __future__ import annotations

import json
from typing import Any


def format_json(payload: Any) -> str:
    """Serialize payload as UTF-8 JSON."""
    return json.dumps(payload, ensure_ascii=False, indent=2)


def format_doctor(data: dict[str, Any]) -> str:
    lines: list[str] = []
    status = "OK" if data["ok"] else "ISSUES FOUND"
    lines.append(f"# wechat-cli doctor [{status}]")
    lines.append(f"- DB directory: `{data['db_dir']}` ({'exists' if data['db_dir_exists'] else 'missing'})")
    lines.append("")
    lines.append("## Databases")
    for name, info in data["databases"].items():
        if isinstance(info, list):
            ok_cnt = sum(1 for item in info if item["readable"])
            total_mb = sum(item["size_bytes"] for item in info) / (1024 * 1024)
            lines.append(f"- `{name}`: {ok_cnt}/{len(info)} shards readable ({total_mb:.1f} MB)")
        else:
            state = f"ok ({info['size_bytes'] / (1024 * 1024):.1f} MB, {info['tables']} tables)" if info["readable"] else "missing"
            lines.append(f"- `{name}`: {state}")

    lines.append("")
    lines.append("## Voice & Transcription")
    v = data["voice"]
    lines.append(f"- `libopus`: {v['libopus'] or 'missing'}")
    lines.append(f"- `pilk` (SILK v3): {'installed' if v['pilk'] else 'not installed (optional)'}")
    lines.append(f"- `whisper-cli`: {v['whisper_bin'] or 'missing'}")
    lines.append(f"- Whisper model: {v['whisper_model'] or 'missing'}")

    lines.append("")
    lines.append("## Privacy Config")
    p = data["privacy"]
    lines.append(
        f"- Config file: `{p['config_path']}` "
        f"({'exists, mode=' + (p['mode'] or '?') if p['exists'] else 'not created'})"
    )
    lines.append(f"- `excluded_chats`: {p['excluded_count']} configured")
    lines.append(f"- `todo_only_chats`: {p['todo_only_count']} configured")
    if data["warnings"]:
        lines.append("")
        lines.append("## Warnings")
        for w in data["warnings"]:
            lines.append(f"- {w}")
    return "\n".join(lines)


def format_chats(data: dict[str, Any]) -> str:
    chats = data["chats"]
    lines = [f"# Chats ({len(chats)})"]
    for c in chats:
        unread = f" [{c['unread_count']} unread]" if c["unread_count"] > 0 else ""
        boundary = f" [BOUNDARY: {c['privacy_boundary']}]" if c.get("privacy_boundary") else ""
        summary = (c.get("summary") or "").replace("\n", " ")[:60]
        lines.append(
            f"- {c['last_time']} | ({c['chat_type']}) {c['display_name']} `{c['username']}`{unread}{boundary}"
        )
        if summary:
            lines.append(f"  {summary}")
    return "\n".join(lines)


def format_messages(data: dict[str, Any]) -> str:
    header = f"# {data['chat_name']} (`{data['chat']}`) — {data['count']} messages"
    lines = [header]
    if data.get("privacy_notice"):
        lines.append(f"> {data['privacy_notice']}")
    for m in data["messages"]:
        sender = m.get("sender_name") or m.get("sender") or ""
        prefix = f"[{m['time']}] {sender}: " if sender else f"[{m['time']}] "
        lines.append(f"{prefix}{m['summary']}")
    return "\n".join(lines)


def format_search(data: dict[str, Any]) -> str:
    lines = [f"# Search `{data['query']}` — {data['count']} hits"]
    for hit in data["results"]:
        boundary = f" [{hit['privacy_boundary']}]" if hit.get("privacy_boundary") else ""
        sender = f" ({hit['sender_name']})" if hit.get("sender_name") else ""
        lines.append(
            f"- [{hit['time']}] {hit['chat_name']}{sender}{boundary}: {hit['summary']}"
        )
    return "\n".join(lines)


def format_pay(data: dict[str, Any]) -> str:
    s = data["summary"]
    lines = [
        f"# WeChat Pay ({data['count']} records)",
        f"- Expense: {s['expense_total']:.2f} CNY | Income: {s['income_total']:.2f} CNY | Refund: {s['refund_total']:.2f} CNY | Net: {s['net_expense']:.2f} CNY",
        "",
    ]
    for rec in data["records"]:
        amt = f"{rec['amount']:.2f} {rec['currency']}" if rec["amount"] is not None else (rec["amount_text"] or "-")
        merchant = rec["merchant"] or rec["title"]
        method = f" via {rec['payment_method']}" if rec["payment_method"] else ""
        lines.append(
            f"- [{rec['time']}] ({rec['direction']}) {amt} | {merchant} — {rec['title']}{method}"
        )
    return "\n".join(lines)


def format_biz(data: dict[str, Any]) -> str:
    lines = [f"# Biz / Service Messages ({data['count']})"]
    for rec in data["records"]:
        lines.append(f"- [{rec['time']}] {rec['account_name']} ({rec['kind']}): {rec['title'] or rec['summary']}")
        if rec.get("topline_value"):
            lines.append(f"  {rec.get('topline_key', '')}: {rec['topline_value']}")
        for k, v in (rec.get("fields") or {}).items():
            lines.append(f"  - {k}: {v}")
        for art in (rec.get("articles") or [])[:3]:
            url_part = f" ({art['url']})" if art.get("url") else ""
            lines.append(f"  * {art['title']}{url_part}")
    return "\n".join(lines)


def format_moments(data: dict[str, Any]) -> str:
    lines = [f"# Moments ({data['count']})"]
    for m in data["moments"]:
        loc = f" @ {m['location']['poi_name'] or m['location']['city']}" if m.get("location") else ""
        lines.append(f"- [{m['time']}] {m['display_name']}{loc}")
        if m["text"]:
            lines.append(f"  {m['text']}")
        if m.get("link"):
            lk = m["link"]
            lines.append(f"  [Link] {lk['title']} {lk['url']}".strip())
        if m.get("finder"):
            lines.append(f"  [Finder] {m['finder']['nickname']}: {m['finder']['description']}")
        meta_parts = []
        if m["media_count"]:
            meta_parts.append(f"{m['media_count']} media")
        if m["likes"]:
            meta_parts.append(f"{len(m['likes'])} likes")
        if m["comments"]:
            meta_parts.append(f"{len(m['comments'])} comments")
        if meta_parts:
            lines.append(f"  ({', '.join(meta_parts)})")
    return "\n".join(lines)


def format_moments_interactions(data: dict[str, Any]) -> str:
    lines = [f"# Moments Interactions ({data['count']})"]
    for item in data["interactions"]:
        unread = " [UNREAD]" if item["is_unread"] else ""
        if item["kind"] == "like":
            lines.append(f"- [{item['time']}] {item['from_name']} liked feed {item['feed_id']}{unread}")
        else:
            target = f" -> {item['to_name']}" if item.get("to_name") else ""
            lines.append(
                f"- [{item['time']}] {item['from_name']}{target} ({item['kind']}): {item['content']}{unread}"
            )
    return "\n".join(lines)


def format_solitaires(data: dict[str, Any]) -> str:
    lines = [f"# Solitaires ({data['count']})"]
    for s in data["solitaires"]:
        boundary = f" [{s['privacy_boundary']}]" if s.get("privacy_boundary") else ""
        lines.append(f"- [{s['time']}] {s['chat_name']}{boundary}: {s['header'] or '(untitled)'}")
        for entry in s["entries"][:15]:
            lines.append(f"  {entry}")
        if len(s["entries"]) > 15:
            lines.append(f"  ... (+{len(s['entries']) - 15} more)")
    return "\n".join(lines)


def format_friend_requests(data: dict[str, Any]) -> str:
    lines = [f"# Friend Requests ({data['count']})"]
    for r in data["requests"]:
        arrow = "<-" if r["direction"] == "incoming" else "->"
        scene = f" [{r['scene_label']}]" if r.get("scene_label") else ""
        lines.append(
            f"- [{r['time']}] {arrow} {r['display_name']} `{r['username']}`{scene}: {r['content']}"
        )
    return "\n".join(lines)


def format_voice_list(data: dict[str, Any]) -> str:
    lines = [f"# Voice Messages ({data['count']})"]
    for v in data["voices"]:
        boundary = f" [{v['privacy_boundary']}]" if v.get("privacy_boundary") else ""
        cached = f" | cached: {v['cached_transcript']}" if v.get("cached_transcript") else ""
        lines.append(
            f"- [{v['time']}] id={v['voice_id']} | {v['chat_name']}{boundary} | "
            f"{v['format']} ({v['size_bytes']} B){cached}"
        )
    return "\n".join(lines)
