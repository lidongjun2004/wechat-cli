"""Read-only macOS Messages (~/Library/Messages/chat.db) bank SMS alert parser.

Strictly opens ``chat.db`` read-only, supports macOS Ventura+ binary ``attributedBody``
(NSArchiver/streamtyped) decoding alongside the ``text`` column, filters exclusively for
official bank service numbers (e.g. 95555 CMB, 95588 ICBC, 95533 CCB, etc.), discards
OTPs/marketing/personal messages, and degrades gracefully when unavailable or lacking
Full Disk Access.
"""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

DEFAULT_MAC_SMS_DB = Path("~/Library/Messages/chat.db")
APPLE_EPOCH_OFFSET = 978307200  # 2001-01-01 00:00:00 UTC

BANK_SHORTCODES: dict[str, str] = {
    "95555": "招商银行",
    "95588": "工商银行",
    "95533": "建设银行",
    "95599": "农业银行",
    "95566": "中国银行",
    "95559": "交通银行",
    "95558": "中信银行",
    "95528": "浦发银行",
    "95561": "兴业银行",
    "95568": "民生银行",
    "95595": "光大银行",
    "95577": "华夏银行",
    "95508": "广发银行",
    "95511": "平安银行",
    "95580": "邮储银行",
    "95526": "北京银行",
    "95594": "上海银行",
    "95574": "宁波银行",
}

_BANK_SIGNATURE_BRANDS: tuple[tuple[str, str], ...] = (
    ("招商银行信用卡", "招商银行信用卡"),
    ("招行信用卡", "招商银行信用卡"),
    ("掌上生活", "招商银行信用卡"),
    ("招商银行", "招商银行"),
    ("招行", "招商银行"),
    ("工商银行", "工商银行"),
    ("工行", "工商银行"),
    ("建设银行", "建设银行"),
    ("建行", "建设银行"),
    ("农业银行", "农业银行"),
    ("农行", "农业银行"),
    ("中国银行", "中国银行"),
    ("交通银行", "交通银行"),
    ("中信银行信用卡", "中信银行信用卡"),
    ("中信银行", "中信银行"),
    ("浦发银行", "浦发银行"),
    ("兴业银行", "兴业银行"),
    ("民生银行", "民生银行"),
    ("光大银行", "光大银行"),
    ("华夏银行", "华夏银行"),
    ("广发银行", "广发银行"),
    ("平安银行", "平安银行"),
    ("邮储银行", "邮储银行"),
    ("微众银行", "微众银行"),
    ("网商银行", "网商银行"),
)

_SMS_SKIP_KEYWORDS: tuple[str, ...] = (
    "验证码",
    "动态码",
    "校验码",
    "动态密码",
    "短信口令",
    "登录密码",
    "密码重置",
    "修改密码",
    "安全提醒",
    "防诈骗",
    "退订",
    "回T退订",
    "回复TD",
    "拒收请回复",
    "账单已出",
    "本期应还",
    "最后还款日",
    "最低还款",
    "邀请您",
    "诚邀您",
    "特邀客户",
    "临时额度",
    "固定额度",
    "额度调整",
    "限额",
    "交易上限",
    "已启用",
    "启用成功",
    "已开通",
    "开通成功",
    "预授权冻结",
    "请留意后续扣款",
    "尚未入账",
    "积分即将过期",
    "点击链接",
    "点击查收",
    "免费领取",
    "免费赢",
    "免费抽",
    "抽奖",
    "数量有限",
    "先到先得",
    "参与活动",
    "随机获得",
    "随机减",
    "消费红包",
    "幸运红包",
    "立减金",
    "支付券",
    "云网券",
    "贴金券",
    "返现券",
    "汇率补贴",
    "定期存款热销",
    "个人养老金",
    "理财产品推荐",
    "感谢您申办",
    "余额查询",
)

_SMS_TX_SIGNALS: tuple[str, ...] = (
    "消费",
    "支出",
    "扣款",
    "扣费",
    "快捷支付",
    "支付",
    "付款",
    "刷卡",
    "入账",
    "收入",
    "转入",
    "转出",
    "转账",
    "汇入",
    "汇出",
    "工资",
    "代发",
    "退款",
    "退货",
    "冲正",
    "退回",
    "还款",
    "取现",
    "提现",
    "存入",
    "结息",
    "报销",
    "赎回",
    "申购",
)

_CARD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:账户|账号|尾号|一卡通|储蓄卡|借记卡|信用卡|招行卡|工行卡|卡号|卡)\s*[*（(\[]*\s*(\d{4})\s*[)）\]]*"),
    re.compile(r"\*{2,}(\d{4})\b"),
)

_BALANCE_RE = re.compile(
    r"(?:活期余额|可用余额|当前余额|账户余额|卡内余额|人民币余额|余额)[为是:：\s]*(?:人民币|RMB|CNY|￥|¥)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(?:元)?"
)

_TX_AMOUNT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 1. Explicit action followed by currency prefix + amount (e.g. "入账工资，人民币88337.13" / "完成扣款人民币93.72")
    re.compile(
        r"(?:消费|支出|扣款|扣费|快捷支付|支付|付款|刷卡|入账|收入|转入|转出|转账|汇入|汇出|工资|代发|退款|退货|冲正|退回|还款|取现|提现|存入|结息|报销|赎回|申购)"
        r"[^。；;\n]{0,24}?"
        r"(?P<sign>[+\-])?\s*(?P<cur>人民币|RMB|CNY|￥|¥|USD|\$|HK\$|HKD|EUR|€|GBP|£|JPY|港币|美元)\s*(?P<num>\d[\d,]*(?:\.\d{1,2})?)(?![%％年月日时分天号位])"
    ),
    # 2. Explicit action followed by amount + mandatory unit "元" (e.g. "快捷支付7056.75元" / "汇入10000.00元")
    re.compile(
        r"(?:消费|支出|扣款|扣费|快捷支付|支付|付款|刷卡|入账|收入|转入|转出|转账|汇入|汇出|工资|代发|退款|退货|冲正|退回|还款|取现|提现|存入|结息|报销|赎回|申购)"
        r"[^。；;\n]{0,24}?"
        r"(?P<sign>[+\-])?\s*(?P<cur>)(?P<num>\d[\d,]*(?:\.\d{1,2})?)\s*元"
    ),
    # 3. Standalone currency prefix + amount (e.g. "人民币68.00元")
    re.compile(
        r"(?P<sign>[+\-])?\s*(?P<cur>人民币|RMB|CNY|￥|¥|USD|\$|HK\$|HKD|EUR|€|GBP|£|港币|美元)\s*(?P<num>\d[\d,]*(?:\.\d{1,2})?)(?![%％年月日时分天号位])"
    ),
)

_MERCHANT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:商户名称|商户|交易商户|收款方|对方户名|对方账户)[为是:：\s]*([^，。,；;\n()（）]{2,40})"),
    re.compile(r"在财付通-微信支付-([^，。,；;\n]{2,40}?)快捷支付"),
    re.compile(r"在\s*([^，。,；;\n]{2,45}?)\s*(?:完成扣款|快捷支付|消费|支付|付款|刷卡|支出|扣款)"),
    re.compile(r"(?:支出|收入|消费|扣款)\s*[（(]([^)）]{2,40})[)）]"),
    re.compile(r"向\s*([^\s，。,；;\n]{2,36}?)\s*(?:转账|转出|汇出|还款|支付)"),
    re.compile(r"收到\s*([^\s，。,；;\n]{2,36}?)\s*(?:转入|转账|汇入|付款|退款)"),
)

_DISCLAIMER_RE = re.compile(r"(?:如|若)[^。；;\n]{0,24}(?:退回|退款|处理|联系|详询)[^。；;\n]*")

_SMS_DT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?"), "ymd"),
    (re.compile(r"(\d{1,2})[-/月](\d{1,2})日?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?"), "md"),
)

_CUR_MAP: dict[str, str] = {
    "人民币": "CNY",
    "RMB": "CNY",
    "CNY": "CNY",
    "￥": "CNY",
    "¥": "CNY",
    "USD": "USD",
    "$": "USD",
    "HK$": "HKD",
    "HKD": "HKD",
    "EUR": "EUR",
    "€": "EUR",
    "GBP": "GBP",
    "£": "GBP",
    "JPY": "JPY",
    "港币": "HKD",
    "美元": "USD",
}


def decode_attributed_body(blob: bytes | memoryview | None) -> str:
    """Extract UTF-8 text from macOS Messages ``attributedBody`` (NSArchiver/streamtyped)."""
    if not blob:
        return ""
    data = bytes(blob)
    if not data:
        return ""

    # Locate NSString / NSMutableString class marker in typedstream blob
    for marker in (b"NSString", b"NSMutableString"):
        idx = data.find(marker)
        if idx < 0:
            continue
        search_start = idx + len(marker)
        plus = data.find(b"\x01+", search_start, search_start + 40)
        if plus < 0:
            plus = data.find(b"+", search_start, search_start + 40)
            if plus < 0:
                continue
            pos = plus + 1
        else:
            pos = plus + 2

        if pos >= len(data):
            continue
        first = data[pos]
        pos += 1
        if first == 0x81 and pos + 2 <= len(data):
            length = int.from_bytes(data[pos : pos + 2], "little")
            pos += 2
        elif first == 0x82 and pos + 4 <= len(data):
            length = int.from_bytes(data[pos : pos + 4], "little")
            pos += 4
        elif first == 0x83 and pos + 8 <= len(data):
            length = int.from_bytes(data[pos : pos + 8], "little")
            pos += 8
        elif first < 0x80:
            length = first
        else:
            continue

        if length <= 0 or pos + length > len(data):
            continue
        raw_str = data[pos : pos + length].decode("utf-8", errors="replace")
        # Strip Apple attachment placeholder U+FFFC and null control chars
        return raw_str.replace("\ufffc", "").replace("\x00", "").strip()
    return ""


def cocoa_date_to_unix(value: int | None) -> int:
    """Convert Apple Cocoa CoreData timestamp (seconds or nanoseconds since 2001-01-01) to Unix seconds."""
    if not value or value <= 0:
        return 0
    v = int(value)
    if v >= 10**14:
        return int(v // 1_000_000_000) + APPLE_EPOCH_OFFSET
    if v >= 10**11:
        return int(v // 1_000_000) + APPLE_EPOCH_OFFSET
    return v + APPLE_EPOCH_OFFSET


def unix_to_cocoa_ns(ts: int) -> int:
    """Convert Unix seconds to Apple nanosecond timestamp used by modern macOS chat.db."""
    return max(0, int(ts) - APPLE_EPOCH_OFFSET) * 1_000_000_000


def match_bank_sms_sender(handle_id: str, body: str = "") -> str | None:
    """Return canonical bank name if handle_id belongs to an official bank SMS sender, else None."""
    digits = re.sub(r"\D", "", handle_id or "")
    if not digits:
        return None
    # Direct official 5-digit bank shortcodes (exact or prefix like 9555501 / +8695555)
    norm_digits = digits[2:] if digits.startswith("86") and len(digits) > 5 else digits
    for code, bank_name in BANK_SHORTCODES.items():
        if norm_digits == code or (norm_digits.startswith(code) and len(norm_digits) <= 9):
            return bank_name

    # Official gateway numbers (1069... / 1065...) ONLY when body explicitly carries a bank signature
    if norm_digits.startswith(("1069", "1065", "1068")) and body:
        for sig, bank_name in _BANK_SIGNATURE_BRANDS:
            if f"【{sig}】" in body or f"[{sig}]" in body:
                return bank_name
    return None


def _parse_sms_timestamp(body: str, fallback_ts: int) -> int:
    ref_year = dt.datetime.fromtimestamp(fallback_ts).year if fallback_ts > 0 else dt.datetime.now().year
    for rx, kind in _SMS_DT_PATTERNS:
        m = rx.search(body)
        if not m:
            continue
        try:
            if kind == "ymd":
                y, mo, d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
                sec = int(m.group(6)) if m.group(6) else 0
                return int(dt.datetime(y, mo, d, h, mi, sec).timestamp())
            mo, d, h, mi = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
            sec = int(m.group(5)) if m.group(5) else 0
            cand = int(dt.datetime(ref_year, mo, d, h, mi, sec).timestamp())
            # Handle Dec/Jan year rollover when SMS received in early Jan refers to Dec 31
            if fallback_ts > 0 and cand - fallback_ts > 180 * 86400:
                cand = int(dt.datetime(ref_year - 1, mo, d, h, mi, sec).timestamp())
            return cand
        except ValueError:
            continue
    return fallback_ts


def _detect_sms_channel(body: str) -> str:
    lower = body.lower()
    if "支付宝" in body or "alipay" in lower or "花呗" in body:
        return "alipay"
    if "apple pay" in lower or "applepay" in lower or "苹果支付" in body:
        return "apple_pay"
    if "财付通" in body or "微信支付" in body or "wechat" in lower:
        return "wechat_bank_card"
    return "bank_card"


def parse_bank_sms_text(
    body: str,
    handle_id: str,
    msg_ts: int,
    rowid: int = 0,
) -> dict[str, Any] | None:
    """Parse one bank SMS text into a normalized raw ledger entry (or None if OTP/non-tx)."""
    text = (body or "").strip()
    if not text:
        return None

    bank_name = match_bank_sms_sender(handle_id, text)
    if not bank_name:
        return None

    # Refine credit card brand if SMS explicitly states 信用卡
    if "信用卡" in text and "信用卡" not in bank_name and ("招行" in text or "招商银行" in text):
        bank_name = "招商银行信用卡"
    elif "信用卡" in text and "信用卡" not in bank_name and "中信" in text:
        bank_name = "中信银行信用卡"

    # Strictly drop OTPs, marketing, bill statements, and security notices
    if any(skip in text for skip in _SMS_SKIP_KEYWORDS):
        return None
    if not any(sig in text for sig in _SMS_TX_SIGNALS):
        return None

    # Extract balance first and mask it out so balance digits are never mistaken for tx amount
    balance_after: float | None = None
    body_without_bal = text
    m_bal = _BALANCE_RE.search(text)
    if m_bal:
        with suppress(ValueError):
            balance_after = round(float(m_bal.group(1).replace(",", "")), 2)
        body_without_bal = text[: m_bal.start()] + text[m_bal.end() :]

    # Extract transaction amount
    amount: float | None = None
    currency = "CNY"
    sign = ""
    for rx in _TX_AMOUNT_PATTERNS:
        m = rx.search(body_without_bal)
        if not m:
            continue
        try:
            val = abs(float(m.group("num").replace(",", "")))
        except ValueError:
            continue
        if val > 0:
            amount = round(val, 2)
            raw_cur = (m.group("cur") or "").strip()
            currency = _CUR_MAP.get(raw_cur, "CNY")
            sign = m.group("sign") or ""
            break

    if amount is None or amount <= 0:
        return None

    # Extract card last 4 digits — genuine bank transaction alerts identify the account/card
    card_last4 = ""
    for rx in _CARD_PATTERNS:
        m = rx.search(text)
        if m:
            card_last4 = m.group(1)
            break
    if not card_last4:
        return None

    # Strip boilerplate conditional disclaimers (e.g. "如汇款信息有误，银行将退回处理") before flow/merchant detection
    core_body = _DISCLAIMER_RE.sub("", body_without_bal)

    # Extract merchant / counterparty / summary
    merchant = ""
    for rx in _MERCHANT_PATTERNS:
        m = rx.search(core_body)
        if m:
            cand = m.group(1).strip(" ：:()（）-—")
            if cand and not cand.isdigit():
                merchant = cand
                break

    # Detect transaction direction (refund > transfer/repayment > income > expense)
    is_credit_card_repay_in = "信用卡" in text and "还款" in text and any(
        w in text for w in ("已入账", "入账", "到账", "还款成功")
    )
    is_credit_card_repay_out = "信用卡还款" in text or ("向" in text and "信用卡" in text and "还款" in text)

    if any(w in core_body for w in ("退款", "退货", "冲正", "已退回", "退回支付卡", "退回零钱")):
        raw_flow = "refund"
    elif is_credit_card_repay_in or is_credit_card_repay_out:
        raw_flow = "transfer"
    elif sign == "+" or any(
        w in core_body
        for w in ("工资", "代发", "入账", "收入", "转入", "汇入", "存入", "结息", "到账", "分红", "报销", "收到")
    ):
        # Guard against "支出/消费/转出" taking precedence when phrase says "转出已到账"
        if any(w in core_body for w in ("支出", "消费", "扣款", "扣费", "转出", "汇出", "取现", "付款", "快捷支付")):
            raw_flow = "expense"
        else:
            raw_flow = "income"
    else:
        raw_flow = "expense"

    channel = _detect_sms_channel(body_without_bal)
    if not merchant:
        if channel == "alipay":
            merchant = "支付宝快捷支付"
        elif channel == "apple_pay":
            merchant = "Apple Pay消费"
        elif raw_flow == "income" and any(w in body_without_bal for w in ("工资", "代发")):
            merchant = "工资代发"
        elif is_credit_card_repay_in or is_credit_card_repay_out:
            merchant = "信用卡还款"
        elif any(w in body_without_bal for w in ("转出", "转账", "汇出")):
            merchant = "银行卡转出"
        elif any(w in body_without_bal for w in ("转入", "汇入")):
            merchant = "银行卡转入"
        else:
            merchant = f"{bank_name}动账"

    tx_ts = _parse_sms_timestamp(text, fallback_ts=msg_ts)
    clean_desc = re.sub(r"\s+", " ", text).strip()

    return {
        "source": "mac_sms",
        "source_id": f"sms:{handle_id}:{rowid}",
        "timestamp": tx_ts,
        "msg_timestamp": msg_ts,
        "raw_flow": raw_flow,
        "amount": amount,
        "amount_cents": round(amount * 100),
        "currency": currency,
        "merchant": merchant,
        "description": clean_desc,
        "title": f"{bank_name}短信动账",
        "channel": channel,
        "bank_name": bank_name,
        "card_last4": card_last4,
        "balance_after": balance_after,
        "raw_fields": {"handle": handle_id, "sms_body": clean_desc},
        "account": f"sms:{handle_id}",
        "account_name": bank_name,
    }


def inspect_mac_sms_db(sms_db_path: Path | None = None) -> dict[str, Any]:
    """Check whether macOS Messages chat.db exists and is readable without raising."""
    path = (sms_db_path or DEFAULT_MAC_SMS_DB).expanduser()
    if sys.platform != "darwin" and sms_db_path is None:
        return {
            "path": str(path),
            "exists": False,
            "readable": False,
            "status": "unsupported_os",
            "reason": "macOS Messages chat.db is only available on darwin",
        }
    if not path.is_file():
        return {
            "path": str(path),
            "exists": False,
            "readable": False,
            "status": "not_found",
            "reason": f"Messages database not found at {path}",
        }
    try:
        encoded = quote(str(path.resolve()), safe="/:")
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=3.0)
        try:
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only = ON")
            total = conn.execute("SELECT COUNT(*) FROM message").fetchone()[0]
        finally:
            conn.close()
        return {
            "path": str(path),
            "exists": True,
            "readable": True,
            "status": "ok",
            "total_messages": int(total),
        }
    except (OSError, sqlite3.Error) as exc:
        msg = str(exc)
        status = "permission_denied" if "authorization" in msg.lower() or "unable to open" in msg.lower() else "error"
        return {
            "path": str(path),
            "exists": True,
            "readable": False,
            "status": status,
            "reason": f"Cannot read {path} (grant Full Disk Access to terminal if needed): {msg}",
        }


def read_bank_sms_entries(
    sms_db_path: Path | None = None,
    since_ts: int | None = None,
    until_ts: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read and parse bank transaction alerts from macOS Messages chat.db strictly read-only."""
    status_info = inspect_mac_sms_db(sms_db_path)
    if not status_info["readable"]:
        return [], status_info

    path = Path(status_info["path"])
    encoded = quote(str(path.resolve()), safe="/:")
    entries: list[dict[str, Any]] = []
    scanned = 0

    try:
        conn = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True, timeout=5.0)
        try:
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only = ON")

            # Discover candidate handles matching official bank shortcodes or 1069/1065/1068 gateways
            handles: dict[int, str] = {}
            for rid, hid in conn.execute("SELECT ROWID, id FROM handle").fetchall():
                hs = str(hid or "").strip()
                digits = re.sub(r"\D", "", hs)
                norm = digits[2:] if digits.startswith("86") and len(digits) > 5 else digits
                if any(
                    norm == code or (norm.startswith(code) and len(norm) <= 9)
                    for code in BANK_SHORTCODES
                ) or norm.startswith(("1069", "1065", "1068")):
                    handles[int(rid)] = hs

            if not handles:
                return [], {**status_info, "bank_handles": 0, "scanned": 0, "parsed": 0}

            placeholders = ",".join("?" for _ in handles)
            where_parts = [f"m.handle_id IN ({placeholders})", "COALESCE(m.is_from_me, 0) = 0"]
            params: list[Any] = list(handles.keys())

            # Note: handle both nanosecond and legacy second timestamps in SQL safely by filtering in Python
            # when date magnitude is unknown, or using a wide buffer if nanosecond dates dominate.
            sql = (
                f"SELECT m.ROWID, m.handle_id, m.date, m.text, m.attributedBody "
                f"FROM message m WHERE {' AND '.join(where_parts)} "
                f"ORDER BY m.date DESC"
            )
            for rowid, handle_id, raw_date, text_col, attr_body in conn.execute(sql, params):
                msg_ts = cocoa_date_to_unix(raw_date)
                # Apply broad range filter (+/- 1 day buffer for SMS date vs tx date)
                if until_ts is not None and msg_ts > until_ts + 86400:
                    continue
                if since_ts is not None and msg_ts < since_ts - 86400:
                    continue

                scanned += 1
                body = (str(text_col).strip() if text_col else "") or decode_attributed_body(attr_body)
                if not body:
                    continue
                hid = handles.get(int(handle_id or 0), "")
                parsed = parse_bank_sms_text(body, handle_id=hid, msg_ts=msg_ts, rowid=int(rowid))
                if parsed is not None:
                    entries.append(parsed)
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        return [], {
            "path": str(path),
            "exists": True,
            "readable": False,
            "status": "error",
            "reason": str(exc),
        }

    return entries, {
        **status_info,
        "bank_handles": len(handles),
        "scanned": scanned,
        "parsed": len(entries),
    }
