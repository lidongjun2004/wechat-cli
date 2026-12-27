"""Parsers for WeChat 4.x rich messages, Pay/Biz template cards, Moments, and protobuf payloads."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_GROUP_PREFIX_RE = re.compile(r"^([A-Za-z0-9_@.\-]{3,80}):\n", re.DOTALL)
_AMOUNT_RE = re.compile(
    r"(?P<cur>￥|¥|RMB|CNY|USD|\$|HK\$|HKD|EUR|€|GBP|£|JPY)?\s*(?P<num>\d[\d,]*(?:\.\d{1,2})?)"
)

TRANSFER_STATUS_MAP: dict[str, str] = {
    "1": "待收款",
    "3": "已收款",
    "4": "已退还",
    "5": "非实时转账待收款",
    "7": "已退还",
    "8": "对方已收款",
    "9": "已退还",
}

FRIEND_SCENE_MAP: dict[int, str] = {
    1: "通过搜索 QQ/微信号",
    3: "通过微信号搜索",
    6: "通过名片/推荐",
    14: "通过群聊",
    15: "通过手机号",
    17: "通过名片分享",
    18: "通过附近的人",
    25: "通过漂流瓶",
    30: "通过扫一扫",
}

CURRENCY_SYMBOL_MAP: dict[str, str] = {
    "￥": "CNY",
    "¥": "CNY",
    "RMB": "CNY",
    "CNY": "CNY",
    "$": "USD",
    "USD": "USD",
    "HK$": "HKD",
    "HKD": "HKD",
    "€": "EUR",
    "EUR": "EUR",
    "£": "GBP",
    "GBP": "GBP",
    "JPY": "JPY",
}


def parse_local_type(local_type: int) -> tuple[int, int]:
    """Split WeChat 4.x 64-bit local_type into (base_type, sub_type)."""
    val = int(local_type or 0)
    return val & 0xFFFFFFFF, val >> 32


def format_bytes(num_bytes: int | None) -> str:
    """Format byte size into human-readable units."""
    if num_bytes is None or num_bytes < 0:
        return ""
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def safe_parse_xml(text: str) -> ET.Element | None:
    """Parse XML fragment leniently after stripping non-XML prefixes and control chars."""
    if not text:
        return None
    idx = text.find("<")
    if idx < 0:
        return None
    cleaned = _ILLEGAL_XML_RE.sub("", text[idx:]).strip()
    if not cleaned:
        return None
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        return None


def _text(elem: ET.Element | None, path: str, default: str = "") -> str:
    if elem is None:
        return default
    node = elem.find(path)
    if node is None or node.text is None:
        return default
    return html.unescape(node.text).strip()


def _strip_tags(text: str) -> str:
    return html.unescape(_TAG_STRIP_RE.sub("", text or "")).strip()


def split_group_sender_prefix(text: str) -> tuple[str | None, str]:
    """Extract leading ``username:\\n`` prefix used in WeChat group messages."""
    if not text:
        return None, ""
    m = _GROUP_PREFIX_RE.match(text)
    if not m:
        return None, text
    candidate = m.group(1)
    if candidate.lower() in ("http", "https", "mailto", "ftp"):
        return None, text
    return candidate, text[m.end() :]


def parse_protobuf_fields(data: bytes) -> list[tuple[int, int, Any]]:
    """Decode raw protobuf wire fields into a list of (field_number, wire_type, value)."""
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    end = len(data)
    while pos < end:
        key = 0
        shift = 0
        while pos < end:
            b = data[pos]
            pos += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return fields
        field_num = key >> 3
        wire_type = key & 0x07
        if field_num == 0:
            break
        if wire_type == 0:
            val = 0
            shift = 0
            while pos < end:
                b = data[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 70:
                    return fields
            fields.append((field_num, wire_type, val))
        elif wire_type == 1:
            if pos + 8 > end:
                break
            fields.append((field_num, wire_type, data[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            length = 0
            shift = 0
            while pos < end:
                b = data[pos]
                pos += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 35:
                    return fields
            if length < 0 or pos + length > end:
                break
            fields.append((field_num, wire_type, data[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                break
            fields.append((field_num, wire_type, data[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def extract_voice_cached_transcript(packed_info_data: bytes | None) -> str | None:
    """Extract cached voice-to-text transcript from WeChat 4.x packed_info_data protobuf."""
    if not packed_info_data:
        return None
    raw = bytes(packed_info_data)
    for fn, wt, val in parse_protobuf_fields(raw):
        if fn != 5 or wt != 2 or not isinstance(val, bytes) or not val:
            continue
        # Try nested protobuf first (field 2 holds UTF-8 text when prefixed by status field 1)
        nested = parse_protobuf_fields(val)
        for nfn, nwt, nval in nested:
            if nfn == 2 and nwt == 2 and isinstance(nval, bytes) and nval:
                try:
                    decoded = nval.decode("utf-8").strip()
                    if decoded:
                        return decoded
                except UnicodeDecodeError:
                    pass
        # Fallback: direct UTF-8 text in field 5
        try:
            decoded = val.decode("utf-8").strip()
            if decoded and not any(ord(ch) < 9 for ch in decoded):
                return decoded
        except UnicodeDecodeError:
            pass
    return None


@dataclass
class ParsedMessage:
    """Structured representation of a single WeChat message."""

    kind: str
    summary: str
    sender_from_content: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


MAX_RECORD_DEPTH = 5
MAX_RECORD_ITEMS_PER_LEVEL = 200

_RECORD_DATATYPE_KIND: dict[str, str] = {
    "1": "text",
    "2": "image",
    "3": "voice",
    "4": "video",
    "5": "link",
    "6": "location",
    "8": "file",
    "15": "video",
    "16": "sticker",
    "17": "merge_forward",
    "19": "miniprogram",
    "21": "note_record",
    "22": "finder",
    "23": "finder_live",
    "26": "finder",
    "37": "sticker",
}


def _extract_nested_record_root(dataitem: ET.Element) -> ET.Element | None:
    """Locate nested <recordinfo> element or XML text inside a dt=17/21 dataitem."""
    rec_xml = dataitem.find("recordxml")
    if rec_xml is not None:
        ri = rec_xml.find("recordinfo")
        if ri is not None:
            return ri
        if rec_xml.text and "<" in rec_xml.text:
            parsed = safe_parse_xml(html.unescape(rec_xml.text))
            if parsed is not None:
                return parsed.find("recordinfo") or parsed
    rec_item_txt = _text(dataitem, "recorditem")
    if rec_item_txt and "<" in rec_item_txt:
        parsed = safe_parse_xml(rec_item_txt)
        if parsed is not None:
            return parsed.find("recordinfo") or parsed
    desc_raw = _text(dataitem, "datadesc")
    if "<recordinfo" in desc_raw:
        parsed = safe_parse_xml(desc_raw)
        if parsed is not None:
            return parsed.find("recordinfo") or parsed
    return None


def _parse_record_element(
    record_root: ET.Element,
    depth: int = 1,
    max_depth: int = MAX_RECORD_DEPTH,
) -> list[dict[str, Any]]:
    """Recursively expand a <recordinfo> element into structured items up to max_depth."""
    target = record_root if record_root.tag == "recordinfo" else (record_root.find("recordinfo") or record_root)
    datalist = target.find("datalist")
    if datalist is None:
        return []

    items: list[dict[str, Any]] = []
    for dataitem in datalist.findall("dataitem")[:MAX_RECORD_ITEMS_PER_LEVEL]:
        sender = _text(dataitem, "sourcename")
        time_str = _text(dataitem, "sourcetime")
        datatype = dataitem.attrib.get("datatype", "").strip()
        kind = _RECORD_DATATYPE_KIND.get(datatype, f"type_{datatype}" if datatype else "unknown")
        title = _text(dataitem, "datatitle")
        desc = _text(dataitem, "datadesc")

        entry: dict[str, Any] = {
            "sender": sender,
            "time": time_str,
            "datatype": datatype,
            "kind": kind,
            "depth": depth,
            "content": "",
        }

        if datatype == "1":
            refer = dataitem.find("refermsgitem")
            if refer is not None:
                ref_name = _text(refer, "displayname") or "某人"
                ref_content = _text(refer, "content") or _text(refer, "referdesc")
                if ref_content and len(ref_content) > 100:
                    ref_content = ref_content[:97] + "..."
                entry["content"] = f"{desc} [引用 {ref_name}: {ref_content}]" if ref_content else desc
            else:
                entry["content"] = desc or title
        elif datatype == "2":
            fmt = _text(dataitem, "datafmt")
            entry["content"] = f"[图片.{fmt}]" if fmt else "[图片]"
        elif datatype == "3":
            dur = _text(dataitem, "duration")
            entry["content"] = f"[语音 {dur}s]" if dur.isdigit() and int(dur) > 0 else "[语音]"
        elif datatype in ("4", "15"):
            dur = _text(dataitem, "duration")
            entry["content"] = f"[视频 {dur}s]" if dur.isdigit() and int(dur) > 0 else "[视频]"
        elif datatype == "5":
            wu = dataitem.find("weburlitem")
            link_title = title or _text(wu, "title")
            link_url = _text(wu, "link") or _text(wu, "url") or _text(dataitem, "link")
            entry["content"] = f"[链接] {link_title}" + (f" ({link_url})" if link_url else "")
            if link_url:
                entry["url"] = link_url
        elif datatype == "6":
            loc = dataitem.find("locitem")
            poi = _text(loc, "poiname")
            label = _text(loc, "label")
            place = " - ".join(p for p in (poi, label) if p) or desc or "未知位置"
            entry["content"] = f"[位置] {place}"
        elif datatype == "8":
            size_str = _text(dataitem, "datasize")
            size_bytes = int(size_str) if size_str.isdigit() else None
            size_h = format_bytes(size_bytes)
            fname = title or desc or "未命名文件"
            entry["content"] = f"[文件] {fname}" + (f" ({size_h})" if size_h else "")
            entry["filename"] = fname
            if size_bytes is not None:
                entry["size_bytes"] = size_bytes
        elif datatype == "19":
            ab = dataitem.find("appbranditem")
            app_name = _text(ab, "sourcedisplayname") or _text(ab, "username") or "小程序"
            entry["content"] = f"[小程序:{app_name}] {title}" if title else f"[小程序:{app_name}]"
        elif datatype in ("16", "37"):
            entry["content"] = "[表情]"
        elif datatype in ("17", "21"):
            nested_root = _extract_nested_record_root(dataitem)
            nested_title = title or (_text(nested_root, "title") if nested_root is not None else "") or (
                "合并转发" if datatype == "17" else "笔记记录"
            )
            label_tag = "[合并转发]" if datatype == "17" else "[嵌套记录]"
            if depth >= max_depth:
                entry["title"] = nested_title
                entry["truncated_depth"] = True
                entry["content"] = f"{label_tag} {nested_title} [达到最大展开深度 {max_depth} 层，已截断]"
                entry["items"] = []
            elif nested_root is not None:
                sub_items = _parse_record_element(nested_root, depth=depth + 1, max_depth=max_depth)
                entry["title"] = nested_title
                entry["item_count"] = len(sub_items)
                entry["items"] = sub_items
                entry["content"] = f"{label_tag} {nested_title} ({len(sub_items)}条)"
            else:
                entry["title"] = nested_title
                entry["content"] = f"{label_tag} {nested_title}" + (f": {desc}" if desc and "<" not in desc else "")
                entry["items"] = []
        elif datatype in ("22", "23", "26"):
            entry["content"] = f"[视频号] {title or desc}".strip()
        else:
            entry["content"] = desc or title or f"[{kind}]"

        items.append(entry)
    return items


def _count_record_stats(items: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (total_item_count, max_depth_reached) across a recursive record item tree."""
    total = 0
    max_d = 0
    for item in items:
        total += 1
        d = int(item.get("depth") or 1)
        if d > max_d:
            max_d = d
        sub = item.get("items")
        if isinstance(sub, list) and sub:
            sub_total, sub_max = _count_record_stats(sub)
            total += sub_total
            if sub_max > max_d:
                max_d = sub_max
    return total, max_d


def _parse_record_items(
    record_xml_str: str,
    max_depth: int = MAX_RECORD_DEPTH,
) -> list[dict[str, Any]]:
    """Parse merge-forward <recorditem> XML recursively into nested structured items."""
    root = safe_parse_xml(record_xml_str)
    if root is None:
        return []
    return _parse_record_element(root, depth=1, max_depth=max_depth)


def _parse_refer_msg(appmsg: ET.Element) -> dict[str, Any]:
    refer = appmsg.find("refermsg")
    if refer is None:
        return {}
    ref_type = _text(refer, "type")
    ref_display = _text(refer, "displayname")
    ref_svrid = _text(refer, "svrid")
    ref_raw = _text(refer, "content")
    ref_text = ref_raw
    if ref_raw.startswith("<"):
        nested = safe_parse_xml(ref_raw)
        if nested is not None:
            nested_title = _text(nested, ".//appmsg/title")
            ref_text = nested_title or (_strip_tags(ref_raw) or f"[引用消息 type={ref_type}]")
    return {
        "display_name": ref_display,
        "type": ref_type,
        "svrid": ref_svrid,
        "content": ref_text,
    }


def _parse_appmsg(root: ET.Element, sub_type: int) -> ParsedMessage:
    appmsg = root.find(".//appmsg")
    if appmsg is None:
        return ParsedMessage(kind="appmsg", summary="[应用消息]")

    xml_type_str = _text(appmsg, "type")
    effective_sub = sub_type
    if effective_sub == 0 and xml_type_str.isdigit():
        effective_sub = int(xml_type_str)

    title = _text(appmsg, "title")
    des = _text(appmsg, "des")
    url = _text(appmsg, "url")
    source_name = _text(appmsg, "sourcedisplayname") or _text(root, ".//appinfo/appname")

    # Quote / Reply (57)
    if effective_sub == 57:
        refer = _parse_refer_msg(appmsg)
        ref_author = refer.get("display_name") or "某人"
        ref_content = refer.get("content") or ""
        if len(ref_content) > 120:
            ref_content = ref_content[:117] + "..."
        summary = f"{title} [引用 {ref_author}: {ref_content}]" if ref_content else title
        return ParsedMessage(kind="quote", summary=summary, extra={"reply": title, "refer": refer})

    # File (6)
    if effective_sub == 6:
        total_str = _text(appmsg, "appattach/totallen")
        size_bytes = int(total_str) if total_str.isdigit() else None
        file_ext = _text(appmsg, "appattach/fileext")
        size_human = format_bytes(size_bytes)
        label = f"[文件] {title}" + (f" ({size_human})" if size_human else "")
        return ParsedMessage(
            kind="file",
            summary=label,
            extra={
                "filename": title,
                "size_bytes": size_bytes,
                "size_human": size_human,
                "file_ext": file_ext,
            },
        )

    # Mini Program (33 / 36)
    if effective_sub in (33, 36):
        weapp_user = _text(appmsg, "weappinfo/username")
        page_path = _text(appmsg, "weappinfo/pagepath")
        app_label = source_name or weapp_user or "小程序"
        summary = f"[小程序:{app_label}] {title}" if title else f"[小程序:{app_label}]"
        return ParsedMessage(
            kind="miniprogram",
            summary=summary,
            extra={
                "app_name": app_label,
                "title": title,
                "description": des,
                "page_path": page_path,
                "weapp_username": weapp_user,
            },
        )

    # Transfer (2000)
    if effective_sub == 2000:
        pay = appmsg.find("wcpayinfo")
        fee_desc = _text(pay, "feedesc")
        pay_sub = _text(pay, "paysubtype")
        memo = _text(pay, "pay_memo")
        transfer_id = _text(pay, "transferid")
        status_label = TRANSFER_STATUS_MAP.get(pay_sub, f"状态{pay_sub}" if pay_sub else "")
        parts = ["[转账]"]
        if fee_desc:
            parts.append(fee_desc)
        if status_label:
            parts.append(f"({status_label})")
        if memo:
            parts.append(f"备注: {memo}")
        return ParsedMessage(
            kind="transfer",
            summary=" ".join(parts),
            extra={
                "amount_text": fee_desc,
                "amount": extract_amount(fee_desc)[0],
                "status_code": pay_sub,
                "status": status_label,
                "memo": memo,
                "transfer_id": transfer_id,
            },
        )

    # Red Packet (2001)
    if effective_sub == 2001:
        pay = appmsg.find("wcpayinfo")
        wish = _text(pay, "sendertitle") or _text(pay, "receivertitle") or title
        scene_text = _text(pay, "scenetext")
        summary = f"[红包] {wish}" + (f" ({scene_text})" if scene_text else "")
        return ParsedMessage(
            kind="redpacket",
            summary=summary,
            extra={
                "title": wish,
                "scene_text": scene_text,
                "pay_msg_id": _text(pay, "paymsgid"),
            },
        )

    # Merge-forward chat record (19) — supports recursive nested chat records
    if effective_sub == 19:
        record_raw = _text(appmsg, "recorditem")
        items = _parse_record_items(record_raw, max_depth=MAX_RECORD_DEPTH) if record_raw else []
        total_items, max_depth_reached = _count_record_stats(items)
        nested_note = f", {max_depth_reached}层" if max_depth_reached > 1 else ""
        count_note = f" ({total_items}条{nested_note})" if total_items else ""
        summary = f"[合并转发] {title}{count_note}"
        return ParsedMessage(
            kind="merge_forward",
            summary=summary,
            extra={
                "title": title,
                "description": des,
                "item_count": len(items),
                "total_items": total_items,
                "max_depth": max_depth_reached,
                "items": items,
            },
        )

    # Custom emoticon / sticker (8)
    if effective_sub == 8:
        md5_val = _text(appmsg, "emoticonmd5") or _text(appmsg, "emojiinfo/md5")
        return ParsedMessage(kind="sticker", summary="[表情]", extra={"md5": md5_val})

    # Video channel / Finder feed (51)
    if effective_sub == 51:
        finder = appmsg.find("finderFeed")
        nickname = _text(finder, "nickname")
        desc = _text(finder, "desc") or title
        summary = f"[视频号] {nickname}: {desc}" if nickname else f"[视频号] {desc}"
        return ParsedMessage(
            kind="finder",
            summary=summary,
            extra={"nickname": nickname, "description": desc},
        )

    # Group solitaire message (53)
    if effective_sub == 53:
        sol_info = _text(appmsg, "solitaire_info")
        parsed_sol = parse_solitaire_record(
            header="",
            footer="",
            content=title,
            solitaire_string=sol_info,
        )
        sol_title = parsed_sol["title"] or "群接龙"
        cnt = parsed_sol["item_count"]
        summary = f"[接龙] {sol_title}" + (f" ({cnt}条)" if cnt else "")
        return ParsedMessage(
            kind="solitaire",
            summary=summary,
            extra=parsed_sol,
        )

    # Music / media share card (62 / 3 / 4)
    if effective_sub in (3, 4, 62):
        data_url = _text(appmsg, "dataurl") or url
        label = "[音乐]" if effective_sub == 3 else "[分享卡片]"
        summary = f"{label} {title}" if title else label
        if des:
            summary += f" - {des}"
        return ParsedMessage(
            kind="share_card",
            summary=summary,
            extra={"sub_type": effective_sub, "title": title, "description": des, "url": data_url},
        )

    # File uploading placeholder (74)
    if effective_sub == 74:
        return ParsedMessage(
            kind="file",
            summary=f"[文件] {title}" if title else "[文件]",
            extra={"filename": title, "uploading": True},
        )

    # Template card inside mmreader
    if appmsg.find(".//mmreader/template_detail") is not None:
        card = parse_template_card_from_xml(root)
        summary = f"[模板卡片] {card['title']}"
        if card.get("topline_value"):
            summary += f" | {card.get('topline_key', '')} {card['topline_value']}".rstrip()
        return ParsedMessage(kind="template_card", summary=summary, extra=card)

    # Multi-article push / link card (5 or default)
    articles = parse_mmreader_articles(root)
    if articles and not url:
        first_title = articles[0].get("title") or title
        summary = f"[文章推送] {first_title}" + (f" (+{len(articles) - 1}篇)" if len(articles) > 1 else "")
        return ParsedMessage(kind="articles", summary=summary, extra={"articles": articles})

    if url or effective_sub == 5:
        summary = f"[链接] {title}" if title else "[链接]"
        if url:
            summary += f" ({url})"
        return ParsedMessage(
            kind="link",
            summary=summary,
            extra={
                "title": title,
                "description": des,
                "url": url,
                "source": source_name,
            },
        )

    fallback = title or des or f"[应用消息 type={effective_sub}]"
    return ParsedMessage(
        kind="appmsg",
        summary=fallback,
        extra={"sub_type": effective_sub, "title": title, "description": des, "url": url},
    )


def parse_message(
    local_type: int,
    content: str,
    packed_info_data: bytes | None = None,
    is_group: bool = False,
) -> ParsedMessage:
    """Parse any WeChat 4.x message row into a structured ParsedMessage."""
    base_type, sub_type = parse_local_type(local_type)
    sender_prefix: str | None = None
    body = content or ""

    if is_group and body:
        sender_prefix, body = split_group_sender_prefix(body)

    if base_type == 1:
        return ParsedMessage(kind="text", summary=body.strip(), sender_from_content=sender_prefix)

    if base_type == 3:
        return ParsedMessage(kind="image", summary="[图片]", sender_from_content=sender_prefix)

    if base_type == 34:
        root = safe_parse_xml(body)
        voicemsg = root.find(".//voicemsg") if root is not None else None
        duration_ms = 0
        voice_format = ""
        if voicemsg is not None:
            vl = voicemsg.attrib.get("voicelength", "")
            if vl.isdigit():
                duration_ms = int(vl)
            voice_format = voicemsg.attrib.get("voiceformat", "")
        transcript = extract_voice_cached_transcript(packed_info_data)
        dur_str = f"{duration_ms / 1000:.1f}s" if duration_ms > 0 else ""
        if transcript:
            summary = f"[语音 {dur_str}] {transcript}".strip()
        else:
            summary = f"[语音 {dur_str}]".strip() if dur_str else "[语音]"
        return ParsedMessage(
            kind="voice",
            summary=summary,
            sender_from_content=sender_prefix,
            extra={
                "duration_ms": duration_ms,
                "voice_format": voice_format,
                "cached_transcript": transcript,
            },
        )

    if base_type == 42:
        root = safe_parse_xml(body)
        nickname = root.attrib.get("nickname", "") if root is not None else ""
        alias = root.attrib.get("alias", "") if root is not None else ""
        return ParsedMessage(
            kind="card",
            summary=f"[名片] {nickname or alias}",
            sender_from_content=sender_prefix,
            extra={"nickname": nickname, "alias": alias},
        )

    if base_type == 43:
        root = safe_parse_xml(body)
        video = root.find(".//videomsg") if root is not None else None
        play_len = int(video.attrib["playlength"]) if video is not None and video.attrib.get("playlength", "").isdigit() else 0
        summary = f"[视频 {play_len}s]" if play_len else "[视频]"
        return ParsedMessage(
            kind="video",
            summary=summary,
            sender_from_content=sender_prefix,
            extra={"duration_sec": play_len},
        )

    if base_type == 47:
        return ParsedMessage(kind="sticker", summary="[表情]", sender_from_content=sender_prefix)

    if base_type == 48:
        root = safe_parse_xml(body)
        loc = root.find(".//location") if root is not None else None
        if loc is not None:
            poi = loc.attrib.get("poiname", "")
            label = loc.attrib.get("label", "")
            city = loc.attrib.get("cityname", "")
            lat = loc.attrib.get("x", "")
            lng = loc.attrib.get("y", "")
            place = " - ".join(p for p in (poi, label) if p) or city or "未知位置"
            return ParsedMessage(
                kind="location",
                summary=f"[位置] {place}",
                sender_from_content=sender_prefix,
                extra={
                    "poi_name": poi,
                    "label": label,
                    "city": city,
                    "latitude": lat,
                    "longitude": lng,
                },
            )
        return ParsedMessage(kind="location", summary="[位置]", sender_from_content=sender_prefix)

    if base_type == 50:
        return ParsedMessage(kind="voip", summary="[音视频通话]", sender_from_content=sender_prefix)

    if base_type == 49:
        root = safe_parse_xml(body)
        if root is not None:
            parsed = _parse_appmsg(root, sub_type)
            parsed.sender_from_content = sender_prefix
            return parsed
        return ParsedMessage(
            kind="appmsg",
            summary=body.strip() or "[应用消息]",
            sender_from_content=sender_prefix,
        )

    if base_type == 10000:
        clean = _strip_tags(body)
        return ParsedMessage(
            kind="system",
            summary=f"[系统] {clean}" if clean else "[系统消息]",
            sender_from_content=sender_prefix,
        )

    clean_fallback = _strip_tags(body) if "<" in body else body.strip()
    return ParsedMessage(
        kind=f"type_{base_type}",
        summary=clean_fallback or f"[消息 type={base_type}]",
        sender_from_content=sender_prefix,
        extra={"base_type": base_type, "sub_type": sub_type},
    )


def extract_amount(text: str) -> tuple[float | None, str]:
    """Extract numeric monetary amount and ISO currency code from a formatted string."""
    if not text:
        return None, "CNY"
    m = _AMOUNT_RE.search(text)
    if not m:
        return None, "CNY"
    raw_cur = (m.group("cur") or "").strip()
    currency = CURRENCY_SYMBOL_MAP.get(raw_cur, "CNY")
    num_str = m.group("num").replace(",", "")
    try:
        return float(num_str), currency
    except ValueError:
        return None, currency


def parse_mmreader_articles(root: ET.Element) -> list[dict[str, Any]]:
    """Extract official-account article items from mmreader/category/item."""
    articles: list[dict[str, Any]] = []
    for item in root.findall(".//mmreader/category/item"):
        title = _text(item, "title")
        url = _text(item, "url")
        digest = _text(item, "digest") or _text(item, "summary")
        pub_time = _text(item, "pub_time")
        if title or url:
            articles.append(
                {
                    "title": title,
                    "digest": digest,
                    "url": url,
                    "pub_time": int(pub_time) if pub_time.isdigit() else None,
                }
            )
    return articles


def parse_template_card_from_xml(root: ET.Element) -> dict[str, Any]:
    """Parse mmreader/template_header and mmreader/template_detail into structured fields."""
    header = root.find(".//mmreader/template_header")
    detail = root.find(".//mmreader/template_detail")

    title = (
        _text(header, "title")
        or _text(root, ".//appmsg/title")
        or _text(root, ".//mmreader/category/item/title")
    )
    display_name = _text(header, "display_name")
    first_data = _text(header, "first_data")
    transaction_id = _text(header, "transaction_id")
    url = _text(header, "header_jump_url") or _text(root, ".//appmsg/url")
    des = _text(root, ".//appmsg/des")

    topline_key = _text(detail, "line_content/topline/key/word")
    topline_value = _text(detail, "line_content/topline/value/word")

    fields: dict[str, str] = {}
    if detail is not None:
        for line in detail.findall("line_content/lines/line"):
            k = _text(line, "key/word").rstrip("：:")
            v = _text(line, "value/word")
            if k:
                fields[k] = v

    return {
        "title": title,
        "display_name": display_name,
        "first_data": first_data,
        "transaction_id": transaction_id,
        "topline_key": topline_key,
        "topline_value": topline_value,
        "fields": fields,
        "description": des,
        "url": url,
    }


def _classify_pay_direction(title: str, topline_key: str, fields: dict[str, str]) -> str:
    combined = f"{title} {topline_key}"
    if any(w in combined for w in ("记账日报", "月报", "周报", "账单汇总")) or (
        "昨日支出" in fields or "本月统计" in fields
    ):
        return "summary"
    if any(w in combined for w in ("退款", "退回")):
        return "refund"
    if any(w in combined for w in ("收款", "到账", "入账", "提现成功", "返现")):
        return "income"
    if any(w in combined for w in ("支付", "付款", "扣费", "消费", "缴费", "自动续费", "零钱通转入")):
        return "expense"
    return "notice"


def parse_pay_record(
    content: str,
    create_time: int,
    local_id: int = 0,
    server_id: int = 0,
) -> dict[str, Any] | None:
    """Parse a WeChat Pay (gh_3dfda90e39d6) message into a structured bill/notice record."""
    root = safe_parse_xml(content)
    if root is None:
        return None
    card = parse_template_card_from_xml(root)
    title = card["title"]
    fields = card["fields"]
    topline_key = card["topline_key"]
    topline_val = card["topline_value"]

    amount, currency = extract_amount(topline_val)
    if amount is None:
        for amt_key in ("付款金额", "支付金额", "退款金额", "收款金额", "扣费金额", "金额"):
            if amt_key in fields:
                amount, currency = extract_amount(fields[amt_key])
                if amount is not None:
                    break

    merchant = ""
    for m_key in ("商户名称", "收款方", "付款方", "收款机构", "交易对方", "商品详情", "缴费单位"):
        if fields.get(m_key):
            merchant = fields[m_key]
            break
    if not merchant and card["display_name"] and card["display_name"] not in ("微信支付", "记账本"):
        merchant = card["display_name"]

    payment_method = ""
    for p_key in ("支付方式", "付款方式", "退款方式", "扣款方式"):
        if fields.get(p_key):
            payment_method = fields[p_key]
            break
    if not payment_method and ("使用" in topline_key or "支付" in topline_key):
        payment_method = topline_key

    trade_desc = fields.get("商品详情") or fields.get("备注") or card["first_data"] or ""
    direction = _classify_pay_direction(title, topline_key, fields)

    return {
        "local_id": local_id,
        "server_id": server_id,
        "create_time": create_time,
        "title": title,
        "direction": direction,
        "merchant": merchant,
        "amount": amount,
        "amount_text": topline_val,
        "currency": currency,
        "payment_method": payment_method,
        "trade_desc": trade_desc,
        "transaction_id": card["transaction_id"],
        "fields": fields,
    }


def parse_biz_record(
    content: str,
    account: str,
    account_name: str,
    create_time: int,
    local_id: int = 0,
    server_id: int = 0,
) -> dict[str, Any]:
    """Parse any service/official account message into a structured card/article/text record."""
    root = safe_parse_xml(content)
    if root is None:
        return {
            "local_id": local_id,
            "server_id": server_id,
            "create_time": create_time,
            "account": account,
            "account_name": account_name,
            "kind": "text",
            "title": "",
            "summary": content.strip(),
            "fields": {},
            "articles": [],
        }

    if root.find(".//mmreader/template_detail") is not None or root.find(".//mmreader/template_header") is not None:
        card = parse_template_card_from_xml(root)
        return {
            "local_id": local_id,
            "server_id": server_id,
            "create_time": create_time,
            "account": account,
            "account_name": account_name or card["display_name"],
            "kind": "template",
            "title": card["title"],
            "topline_key": card["topline_key"],
            "topline_value": card["topline_value"],
            "first_data": card["first_data"],
            "fields": card["fields"],
            "url": card["url"],
            "summary": card["title"] or card["description"],
            "articles": [],
        }

    articles = parse_mmreader_articles(root)
    if articles:
        return {
            "local_id": local_id,
            "server_id": server_id,
            "create_time": create_time,
            "account": account,
            "account_name": account_name,
            "kind": "articles",
            "title": articles[0]["title"],
            "summary": articles[0]["title"],
            "fields": {},
            "articles": articles,
        }

    title = _text(root, ".//appmsg/title")
    des = _text(root, ".//appmsg/des")
    url = _text(root, ".//appmsg/url")
    return {
        "local_id": local_id,
        "server_id": server_id,
        "create_time": create_time,
        "account": account,
        "account_name": account_name,
        "kind": "appmsg",
        "title": title,
        "summary": title or des or _strip_tags(content),
        "url": url,
        "fields": {},
        "articles": [],
    }


def parse_moment_xml(
    xml_text: str,
    tid: int,
    username: str,
    display_name: str,
) -> dict[str, Any]:
    """Parse SnsTimeLine.content XML into a structured Moment entry."""
    root = safe_parse_xml(xml_text)
    if root is None:
        return {
            "tid": tid,
            "username": username,
            "display_name": display_name,
            "create_time": 0,
            "text": "",
            "content_type": None,
            "link": None,
            "location": None,
            "finder": None,
            "media_count": 0,
            "likes": [],
            "comments": [],
        }

    tl = root.find("TimelineObject")
    if tl is None:
        tl = root

    ct_str = _text(tl, "createTime")
    create_time = int(ct_str) if ct_str.isdigit() else 0
    text = _text(tl, "contentDesc")

    co = tl.find("ContentObject")
    co_type = _text(co, "type") or _text(co, "contentStyle")
    co_title = _text(co, "title")
    co_url = _text(co, "contentUrl")
    co_desc = _text(co, "description")
    media_nodes = co.findall("mediaList/media") if co is not None else []

    link = None
    if co_url or co_title:
        link = {"title": co_title, "url": co_url, "description": co_desc}

    loc_node = tl.find("location")
    location = None
    if loc_node is not None:
        poi_name = loc_node.attrib.get("poiName", "").strip()
        city = loc_node.attrib.get("city", "").strip()
        poi_addr = loc_node.attrib.get("poiAddress", "").strip()
        if poi_name or city or poi_addr:
            location = {
                "poi_name": poi_name,
                "city": city,
                "address": poi_addr,
                "latitude": loc_node.attrib.get("latitude", ""),
                "longitude": loc_node.attrib.get("longitude", ""),
            }

    finder_node = co.find("finderFeed") if co is not None else None
    finder = None
    if finder_node is not None:
        f_nick = _text(finder_node, "nickname")
        f_desc = _text(finder_node, "desc")
        if f_nick or f_desc:
            finder = {"nickname": f_nick, "description": f_desc}

    likes: list[str] = []
    comments: list[dict[str, Any]] = []
    extra = root.find("LocalExtraInfo")
    if extra is not None:
        for like in extra.findall("like_user_list/user_comment"):
            if _text(like, "b_deleted") == "1":
                continue
            who = _text(like, "nickname") or _text(like, "username")
            if who:
                likes.append(who)
        for cmt in extra.findall("comment_user_list/user_comment"):
            if _text(cmt, "b_deleted") == "1":
                continue
            cmt_time = _text(cmt, "create_time")
            comments.append(
                {
                    "username": _text(cmt, "username"),
                    "nickname": _text(cmt, "nickname"),
                    "content": _text(cmt, "content"),
                    "ref_username": _text(cmt, "ref_username"),
                    "create_time": int(cmt_time) if cmt_time.isdigit() else 0,
                }
            )

    return {
        "tid": tid,
        "username": username,
        "display_name": display_name,
        "create_time": create_time,
        "text": text,
        "content_type": int(co_type) if co_type.isdigit() else co_type or None,
        "link": link,
        "location": location,
        "finder": finder,
        "media_count": len(media_nodes),
        "likes": likes,
        "comments": comments,
    }


def parse_fmessage_detail(blob: bytes | None) -> list[dict[str, Any]]:
    """Decode binary protobuf entries stored in FMessageTable.fmessage_detail_buf_."""
    if not blob:
        return []
    raw = bytes(blob)
    entries: list[dict[str, Any]] = []
    for fn, wt, val in parse_protobuf_fields(raw):
        if fn != 1 or wt != 2 or not isinstance(val, bytes):
            continue
        text = ""
        ts = 0
        is_sender = 0
        for ifn, iwt, ival in parse_protobuf_fields(val):
            if ifn == 2 and iwt == 2 and isinstance(ival, bytes):
                text = ival.decode("utf-8", errors="replace").strip()
            elif ifn == 3 and iwt == 0 and isinstance(ival, int):
                ts = ival
            elif ifn == 4 and iwt == 0 and isinstance(ival, int):
                is_sender = ival
        if text or ts:
            entries.append({"text": text, "timestamp": ts, "is_sender": bool(is_sender)})
    return entries

FAV_TYPE_MAP: dict[int, str] = {
    1: "text",
    2: "image",
    3: "voice",
    4: "video",
    5: "link",
    6: "location",
    7: "music",
    8: "file",
    14: "chat_record",
    16: "video_sight",
    18: "note",
    19: "miniprogram",
    20: "finder",
}


def parse_favorite_item(
    local_id: int,
    fav_type: int,
    update_time: int,
    xml_content: str,
    from_user: str = "",
    real_chat: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Parse a favorite.db fav_db_item XML record into a structured dictionary."""
    type_name = FAV_TYPE_MAP.get(fav_type, f"type_{fav_type}")
    root = safe_parse_xml(xml_content)
    if root is None:
        return {
            "local_id": local_id,
            "type_code": fav_type,
            "type": type_name,
            "update_time": update_time,
            "from_user": from_user,
            "real_chat": real_chat,
            "title": "",
            "summary": xml_content.strip(),
            "url": "",
            "tags": tags or [],
            "extra": {},
        }

    title = _text(root, "title") or _text(root, ".//weburlitem/pagetitle")
    desc = _text(root, "desc") or _text(root, ".//weburlitem/pagedesc")
    url = _text(root, ".//source/link") or _text(root, ".//weburlitem/clean_url")
    src_from = from_user or _text(root, ".//source/fromusr")
    src_chat = real_chat or _text(root, ".//source/realchatname")

    extra: dict[str, Any] = {}
    items = root.findall(".//datalist/dataitem")

    if fav_type == 6:
        loc = root.find(".//locitem")
        poi = _text(loc, "poiname")
        label = _text(loc, "label")
        extra["location"] = {"poi_name": poi, "label": label}
        summary = f"[位置] {' - '.join(p for p in (poi, label) if p)}"
    elif fav_type == 8:
        first = items[0] if items else None
        fname = _text(first, "datatitle") or title
        fmt = _text(first, "datafmt")
        fsize_str = _text(first, "fullsize")
        fsize = int(fsize_str) if fsize_str.isdigit() else None
        extra.update({"filename": fname, "format": fmt, "size_bytes": fsize, "size_human": format_bytes(fsize)})
        summary = f"[文件] {fname}" + (f" ({format_bytes(fsize)})" if fsize else "")
    elif fav_type == 18:
        # WeChat Note: join text snippets from dataitems
        parts = [title] if title else []
        for item in items:
            t = _text(item, "datadesc") or _text(item, "datatitle")
            if t:
                parts.append(t)
        note_body = "\n".join(parts).strip() or desc
        extra["note_text"] = note_body
        summary = note_body[:300]
    elif fav_type == 14:
        snippets = []
        for item in items[:20]:
            sn = _text(item, "datatitle") or _text(item, "datadesc")
            if sn:
                snippets.append(sn)
        extra["item_count"] = len(items)
        extra["snippets"] = snippets
        summary = f"[聊天记录] {title or desc} ({len(items)}条)"
    elif fav_type == 5:
        first = items[0] if items else None
        link_title = title or _text(first, "datatitle")
        link_desc = desc or _text(first, "datadesc")
        if not url:
            url = _text(first, "link")
        summary = f"[链接] {link_title}" + (f" ({url})" if url else "")
        extra["description"] = link_desc
    else:
        first = items[0] if items else None
        fallback_t = _text(first, "datatitle")
        fallback_d = _text(first, "datadesc")
        fmt = _text(first, "datafmt")
        if fmt:
            extra["format"] = fmt
        if fav_type == 2:
            summary = f"[图片] {title or fallback_t}".strip()
        elif fav_type == 1:
            summary = desc or title or fallback_d
        else:
            summary = title or desc or fallback_t or fallback_d or f"[{type_name}]"

    return {
        "local_id": local_id,
        "type_code": fav_type,
        "type": type_name,
        "update_time": update_time,
        "from_user": src_from,
        "real_chat": src_chat,
        "title": title,
        "summary": summary.strip(),
        "url": url,
        "tags": tags or [],
        "extra": extra,
    }

_SOLITAIRE_LINE_RE = re.compile(r"^\s*(\d+)\s*[.、:：)\]]\s*(.+?)\s*$")
_SOLITAIRE_TAG_RE = re.compile(r"^#接龙\s*")


def _extract_solitaire_header_parts(header_text: str, xml_title: str = "", xml_example: str = "") -> tuple[str, str]:
    """Split a solitaire header into (title, desc) after removing leading #接龙 marker."""
    cleaned_lines: list[str] = []
    for raw_line in (header_text or "").splitlines():
        line = _SOLITAIRE_TAG_RE.sub("", raw_line).strip()
        if line:
            cleaned_lines.append(line)

    if cleaned_lines:
        title = cleaned_lines[0]
        desc_parts = cleaned_lines[1:]
        if xml_example and xml_example not in title and not any(xml_example in d for d in desc_parts):
            desc_parts.append(f"例: {xml_example}")
        return title, "\n".join(desc_parts)

    title = xml_title.strip()
    desc = f"例: {xml_example}" if xml_example else ""
    return title, desc


def parse_solitaire_record(
    header: str = "",
    footer: str = "",
    content: str = "",
    solitaire_string: str = "",
) -> dict[str, Any]:
    """Parse a WeChat 4.x solitaire row (``<solitaire>`` XML, ``<appmsg>`` XML, or plain text).

    Returns clean structured fields (``title``, ``desc``, ``items``, ``entries``, ``sid``, ``creator``)
    and never leaks raw XML strings into ``entries`` or ``items``.
    """
    header_clean = header.strip()
    footer_clean = footer.strip()
    content_clean = content.strip()
    sol_str = solitaire_string.strip()

    sid = ""
    creator = ""
    xml_title = ""
    xml_example = ""
    separator = "."
    items: list[dict[str, Any]] = []

    # Unwrap <appmsg> if solitaire_string or content is wrapped in an appmsg XML envelope
    xml_candidate = sol_str if "<" in sol_str else (content_clean if "<" in content_clean else "")
    root = safe_parse_xml(xml_candidate) if xml_candidate else None
    if root is not None and (root.tag == "msg" or root.find(".//appmsg") is not None):
        appmsg = root.find(".//appmsg") if root.tag != "appmsg" else root
        if appmsg is not None:
            app_title = _text(appmsg, "title")
            if app_title and not content_clean:
                content_clean = app_title
            nested_sol = _text(appmsg, "solitaire_info")
            root = safe_parse_xml(nested_sol) if nested_sol else None

    if root is not None and (root.tag == "solitaire" or root.find("solitaire") is not None):
        sol_node = root if root.tag == "solitaire" else root.find("solitaire")
        assert sol_node is not None
        sid = _text(sol_node, "sid")
        creator = _text(sol_node, "au")
        xml_title = _text(sol_node, "tt") or _text(sol_node, "tl")
        xml_example = _text(sol_node, "ex")
        separator = _text(sol_node, "s") or "."

        for pos, inode in enumerate(sol_node.findall("content/i"), start=1):
            body = _text(inode, "c")
            participant = _text(inode, "u")
            ts_str = _text(inode, "t")
            ts_val = int(ts_str) if ts_str.isdigit() and len(ts_str) >= 9 else 0
            # Note: <r> stores "offset-length" character range in WeChat 4.x, not the item index.
            if body:
                items.append(
                    {
                        "index": pos,
                        "content": body,
                        "participant": participant,
                        "timestamp": ts_val,
                    }
                )

    # Extract missing header lines from plain content, and fall back to numbered-line parsing when XML has no <i> items
    plain_source = content_clean if "<" not in content_clean else (sol_str if "<" not in sol_str else "")
    if plain_source and (not items or not header_clean):
        header_lines_collected: list[str] = []
        seen_item = False
        need_items = not items
        for raw_line in plain_source.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            m = _SOLITAIRE_LINE_RE.match(line)
            if m:
                seen_item = True
                if need_items:
                    items.append(
                        {
                            "index": int(m.group(1)),
                            "content": m.group(2).strip(),
                            "participant": "",
                            "timestamp": 0,
                        }
                    )
            elif not seen_item:
                header_lines_collected.append(line)
        if not header_clean and header_lines_collected:
            header_clean = "\n".join(header_lines_collected)

    # Clean XML out of header/footer if any unexpectedly arrived
    if "<" in header_clean and ">" in header_clean:
        header_clean = _strip_tags(header_clean)
    if "<" in footer_clean and ">" in footer_clean:
        footer_clean = _strip_tags(footer_clean)

    title, desc = _extract_solitaire_header_parts(header_clean, xml_title=xml_title, xml_example=xml_example)
    sep_disp = f"{separator} " if separator in (".", ":") else (separator if separator in ("、", "：") else ". ")
    entries = [f"{it['index']}{sep_disp}{it['content']}" for it in items]

    return {
        "sid": sid,
        "title": title,
        "desc": desc,
        "header": header_clean,
        "footer": footer_clean,
        "creator": creator,
        "item_count": len(items),
        "items": items,
        "entries": entries,
    }
