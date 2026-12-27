"""Unit & end-to-end tests for v0.4.0 ledger:
- macOS Messages chat.db bank SMS parser (text & binary attributedBody NSArchiver)
- CMB 95555 templates (Alipay, Apple Pay, salary, cross-bank transfers, refunds, OTP filtering)
- 3-source cross-dedup (wechat_pay + bank_biz + mac_sms)
- Category-level full & partial refund offsetting + unmatched cross-month refunds
- Automatic cross-card same-amount self-transfer & credit card repayment pairing
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

import zstandard
from test_ledger import WECHAT_PAY_ID, _create_msg_table, _make_template_xml

from wechat_cli.cli import main
from wechat_cli.sms_bank import (
    cocoa_date_to_unix,
    decode_attributed_body,
    parse_bank_sms_text,
    read_bank_sms_entries,
    unix_to_cocoa_ns,
)


def _run_json(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def _encode_attributed_body(text: str) -> bytes:
    """Build a synthetic macOS Ventura+ NSArchiver/streamtyped attributedBody BLOB."""
    utf8 = text.encode("utf-8")
    n = len(utf8)
    if n < 0x80:
        len_bytes = bytes([n])
    elif n <= 0xFFFF:
        len_bytes = b"\x81" + n.to_bytes(2, "little")
    else:
        len_bytes = b"\x82" + n.to_bytes(4, "little")
    return b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + len_bytes + utf8 + b"\x86\x84\x02iI"


def test_attributed_body_decoding_short_and_long() -> None:
    short_msg = "【招商银行】您账户1122于01月05日消费人民币28.50元，余额9971.50元。"
    assert decode_attributed_body(_encode_attributed_body(short_msg)) == short_msg

    long_msg = short_msg + ("附加交易说明信息" * 30)
    assert len(long_msg.encode("utf-8")) > 200
    assert decode_attributed_body(_encode_attributed_body(long_msg)) == long_msg


def test_cmb_95555_sms_templates_and_otp_filtering() -> None:
    ts = int(dt.datetime(2027, 1, 8, 14, 0, 0).timestamp())

    # 1. Alipay quick pay
    p1 = parse_bank_sms_text(
        "您账户1122于01月08日13:55在支付宝快捷支付人民币48.80元，活期余额10500.20元。[招商银行]",
        handle_id="95555",
        msg_ts=ts,
        rowid=1,
    )
    assert p1 is not None
    assert p1["bank_name"] == "招商银行"
    assert p1["card_last4"] == "1122"
    assert p1["raw_flow"] == "expense"
    assert p1["channel"] == "alipay"
    assert p1["amount"] == 48.8
    assert p1["balance_after"] == 10500.2

    # 2. Apple Pay
    p2 = parse_bank_sms_text(
        "您账户2233于01月08日14:10通过Apple Pay消费人民币19.00元，可用余额3200.00元。【招商银行】",
        handle_id="95555",
        msg_ts=ts + 600,
        rowid=2,
    )
    assert p2 is not None
    assert p2["card_last4"] == "2233"
    assert p2["channel"] == "apple_pay"
    assert p2["amount"] == 19.0

    # 3. Salary income
    p3 = parse_bank_sms_text(
        "您账户1122于01月08日15:00入账工资人民币9200.00元，活期余额19700.20元。[招商银行]",
        handle_id="95555",
        msg_ts=ts + 3600,
        rowid=3,
    )
    assert p3 is not None
    assert p3["raw_flow"] == "income"
    assert p3["amount"] == 9200.0

    # 4. Refund
    p4 = parse_bank_sms_text(
        "您账户1122于01月08日16:00收到商户退款人民币48.80元，余额19749.00元。[招商银行]",
        handle_id="95555",
        msg_ts=ts + 7200,
        rowid=4,
    )
    assert p4 is not None
    assert p4["raw_flow"] == "refund"
    assert p4["amount"] == 48.8

    # 5. OTP & marketing & personal messages MUST be filtered out
    assert (
        parse_bank_sms_text("验证码123456，您正在进行消费人民币100元校验，切勿泄露。[招商银行]", "95555", ts, 5)
        is None
    )
    assert (
        parse_bank_sms_text("您的招行信用卡1月账单已出，本期应还人民币2000元，最后还款日25日。[招商银行]", "95555", ts, 6)
        is None
    )
    assert (
        parse_bank_sms_text("我刚才消费了100元，余额还剩500元", "+8613800138000", ts, 7)
        is None
    )

    # 6. Cocoa nanosecond round-trip
    assert cocoa_date_to_unix(unix_to_cocoa_ns(ts)) == ts


def test_graceful_degradation_when_sms_db_missing(tmp_path: Path) -> None:
    entries, info = read_bank_sms_entries(sms_db_path=tmp_path / "missing_chat.db")
    assert entries == []
    assert info["readable"] is False
    assert info["status"] == "not_found"


def test_three_source_dedup_category_refund_netting_and_dual_card_self_transfer(
    capsys, tmp_path: Path
) -> None:
    """Comprehensive v0.4.0 integration scenario simulating user's exact 3-card setup:
    - 1 ICBC card (*3344) via WeChat official service account (bank_biz)
    - 2 CMB cards (*1122 debit, *2233 debit/credit) via macOS Messages 95555 SMS (attributedBody & text)
    - WeChat Pay vouchers (wechat_pay)

    Validates:
      1. 3-source dedup: WeChat Pay *1122 coffee + CMB 95555 SMS *1122 coffee (40s later) -> merged into 1 expense with card balance
      2. Full refund ("bought then returned"): Jacket 399.00 bought & fully refunded 2 days later -> effective_amount=0, completely removed from 购物日用 category & net_expense, hidden in default list, visible with --include-refunded
      3. Partial refund: Grocery 100.00 bought & refunded 30.00 -> net 70.00 in 购物日用
      4. Cross-month unmatched refund: 20.00 refund whose purchase was 40 days ago -> listed in unmatched_refunds and deducted from net_expense without making any category negative
      5. Cross-card same-amount self-transfer WITHOUT self_names configured: CMB *1122 transfers out 3000.00 + ICBC *3344 receives 3000.00 5 min later -> auto-paired as transfer (excluded from both income & expense!)
      6. Dual CMB card internal transfer: CMB *1122 out 1500.00 + CMB *2233 credit card repayment in 1500.00 2 min later -> auto-paired as 信用卡还款 transfer
      7. Standalone Alipay quick-pay (via 95555 attributedBody) & real salary income (via ICBC biz)
    """
    base = tmp_path / "decrypted"
    for sub in ("contact", "session", "message"):
        (base / sub).mkdir(parents=True)

    cctx = zstandard.ZstdCompressor()

    with sqlite3.connect(base / "contact" / "contact.db") as conn:
        conn.execute(
            "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT, encrypt_username TEXT, flag INTEGER, delete_flag INTEGER, verify_flag INTEGER, remark TEXT, nick_name TEXT)"
        )
        conn.execute("CREATE TABLE stranger AS SELECT * FROM contact WHERE 0")
        conn.executemany(
            "INSERT INTO contact VALUES (?, ?, 1, '', '', 0, 0, 8, '', ?)",
            [
                (1, WECHAT_PAY_ID, "微信支付"),
                (2, "biz_icbc_bank", "中国工商银行客户服务"),
            ],
        )

    with sqlite3.connect(base / "session" / "session.db") as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, is_hidden INTEGER, summary TEXT, last_timestamp INTEGER, sort_timestamp INTEGER, last_msg_type INTEGER, last_msg_sender TEXT, last_sender_display_name TEXT)"
        )
        conn.execute("CREATE TABLE SessionNoContactInfoTable (username TEXT PRIMARY KEY, session_title TEXT)")

    with sqlite3.connect(base / "message" / "message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")

    t0 = int(dt.datetime(2027, 1, 10, 10, 0, 0).timestamp())

    # biz_message_0.db (WeChat Pay + ICBC bank_biz)
    with sqlite3.connect(base / "message" / "biz_message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (1, ?, 1)", (WECHAT_PAY_ID,))
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (2, 'biz_icbc_bank', 1)")

        t_pay = _create_msg_table(conn, WECHAT_PAY_ID)
        pay_rows = [
            # 1) Coffee 30.00 via CMB *1122 (matches 95555 SMS 40s later)
            (
                1,
                10001,
                t0,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "星巴克咖啡"},
                    topline_key="使用招商银行储蓄卡(1122)支付",
                    topline_val="￥30.00",
                    display_name="星巴克咖啡",
                ),
            ),
            # 2) Jacket 399.00 via WeChat balance -> will be FULLY refunded 2 days later
            (
                2,
                10002,
                t0 + 3600,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "优衣库官方旗舰店"},
                    topline_key="使用零钱支付",
                    topline_val="￥399.00",
                    display_name="优衣库官方旗舰店",
                ),
            ),
            # 3) Full refund for Jacket 399.00
            (
                3,
                10003,
                t0 + 2 * 86400,
                _make_template_xml(
                    "退款到账通知",
                    {"商户名称": "优衣库官方旗舰店", "退款方式": "退回零钱"},
                    topline_key="退款金额",
                    topline_val="￥399.00",
                ),
            ),
            # 4) Supermarket 100.00 -> partially refunded 30.00 (net 70.00 in 购物日用)
            (
                4,
                10004,
                t0 + 7200,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "盒马鲜生"},
                    topline_key="使用零钱支付",
                    topline_val="￥100.00",
                    display_name="盒马鲜生",
                ),
            ),
            # 5) Partial refund 30.00 for Supermarket
            (
                5,
                10005,
                t0 + 86400,
                _make_template_xml(
                    "退款到账通知",
                    {"商户名称": "盒马鲜生", "退款方式": "退回零钱"},
                    topline_key="退款金额",
                    topline_val="￥30.00",
                ),
            ),
            # 6) Unmatched cross-month refund 20.00 (no matching expense in 30d window)
            (
                6,
                10006,
                t0 + 3 * 86400,
                _make_template_xml(
                    "退款到账通知",
                    {"商户名称": "上月某书店", "退款方式": "退回零钱"},
                    topline_key="退款金额",
                    topline_val="￥20.00",
                ),
            ),
        ]
        for lid, svrid, ts, xml_s in pay_rows:
            conn.execute(
                f"INSERT INTO {t_pay} VALUES (?, ?, ?, ?, 1, ?, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
                (lid, svrid, (5 << 32) | 49, lid, ts, cctx.compress(xml_s.encode())),
            )

        t_icbc = _create_msg_table(conn, "biz_icbc_bank")
        icbc_rows = [
            # ICBC *3344 receives 3000.00 from CMB *1122 5 minutes later -> auto-paired self-transfer!
            (
                1,
                20001,
                t0 + 18300,
                _make_template_xml(
                    "动账提醒",
                    {
                        "交易时间": "2027-01-10 15:05:00",
                        "交易类型": "跨行转入",
                        "交易金额": "+3000.00元",
                        "账户余额": "18000.00元",
                    },
                    first_data="您尾号3344的工商银行账户入账",
                ),
            ),
            # ICBC *3344 real salary income 8000.00
            (
                2,
                20002,
                t0 + 4 * 86400,
                _make_template_xml(
                    "动账提醒",
                    {
                        "交易时间": "2027-01-14 10:00:00",
                        "交易类型": "工资代发",
                        "交易金额": "+8000.00元",
                        "账户余额": "26000.00元",
                    },
                    first_data="您尾号3344的工商银行账户入账",
                ),
            ),
        ]
        for lid, svrid, ts, xml_s in icbc_rows:
            conn.execute(
                f"INSERT INTO {t_icbc} VALUES (?, ?, ?, ?, 2, ?, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
                (lid, svrid, (5 << 32) | 49, lid, ts, cctx.compress(xml_s.encode())),
            )

    # Synthetic macOS Messages chat.db (95555 CMB SMS, testing BOTH attributedBody-only & text rows)
    sms_db = tmp_path / "chat.db"
    with sqlite3.connect(sms_db) as conn:
        conn.execute("CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT)")
        conn.execute(
            "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, handle_id INTEGER, date INTEGER, text TEXT, attributedBody BLOB, is_from_me INTEGER)"
        )
        conn.execute("INSERT INTO handle VALUES (1, '95555')")
        conn.execute("INSERT INTO handle VALUES (2, '+8613900001111')")

        sms_rows = [
            # A) Duplicate of WeChat Pay coffee 30.00 via *1122 (40s later, stored ONLY in attributedBody!)
            (
                1,
                1,
                unix_to_cocoa_ns(t0 + 40),
                None,
                _encode_attributed_body(
                    "您账户1122于01月10日10:00在财付通快捷支付人民币30.00元，活期余额14970.00元。[招商银行]"
                ),
                0,
            ),
            # B) Standalone Alipay quick-pay 55.00 via *1122 (attributedBody only)
            (
                2,
                1,
                unix_to_cocoa_ns(t0 + 10800),
                None,
                _encode_attributed_body(
                    "您账户1122于01月10日13:00在支付宝快捷支付人民币55.00元，活期余额14915.00元。[招商银行]"
                ),
                0,
            ),
            # C) Cross-card self-transfer OUT 3000.00 from CMB *1122 (matches ICBC *3344 IN 5 min later!)
            (
                3,
                1,
                unix_to_cocoa_ns(t0 + 18000),
                "您账户1122于01月10日15:00网银跨行转出人民币3000.00元，活期余额11915.00元。[招商银行]",
                None,
                0,
            ),
            # D) Credit card repayment OUT 1500.00 from CMB *1122
            (
                4,
                1,
                unix_to_cocoa_ns(t0 + 25200),
                None,
                _encode_attributed_body(
                    "您账户1122于01月10日17:00转出人民币1500.00元，活期余额10415.00元。[招商银行]"
                ),
                0,
            ),
            # E) Credit card repayment IN 1500.00 to CMB credit card *2233 (2 min later)
            (
                5,
                1,
                unix_to_cocoa_ns(t0 + 25320),
                None,
                _encode_attributed_body(
                    "您招商银行信用卡2233于01月10日17:02收到还款人民币1500.00元已入账。[招商银行]"
                ),
                0,
            ),
            # F) OTP from 95555 -> MUST be ignored
            (
                6,
                1,
                unix_to_cocoa_ns(t0 + 26000),
                "验证码654321，切勿泄露，您正在支付人民币999.00元。[招商银行]",
                None,
                0,
            ),
            # G) Personal friend SMS -> MUST be ignored
            (
                7,
                2,
                unix_to_cocoa_ns(t0 + 27000),
                "我今天消费人民币500元",
                None,
                0,
            ),
        ]
        conn.executemany("INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)", sms_rows)

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"db_dir": str(base)}), encoding="utf-8")
    os.chmod(cfg_file, 0o600)

    # Empty rules file (proves cross-card self-transfer pairing works even WITHOUT self_names configured!)
    rules_file = tmp_path / "rules.json"
    rules_file.write_text(json.dumps({"include_sms": True}), encoding="utf-8")
    os.chmod(rules_file, 0o600)

    # 1. Run ledger summary
    code, summary = _run_json(
        capsys,
        [
            "ledger",
            "summary",
            "--since",
            "2027-01",
            "--config",
            str(cfg_file),
            "--rules",
            str(rules_file),
            "--sms-db",
            str(sms_db),
            "--json",
        ],
    )
    assert code == 0

    # Real income: ONLY 8000.00 salary (3000.00 ICBC transfer-in & 1500.00 credit card repay-in MUST NOT be income!)
    assert summary["totals"]["income"] == 8000.0

    # Expenses:
    #   Coffee: 30.00 (merged wechat_pay + mac_sms -> 1 record!) -> effective 30.00 (餐饮)
    #   Jacket: 399.00 -> FULL REFUND 399.00 -> effective 0.00 (REMOVED from 购物日用!)
    #   Supermarket: 100.00 -> PARTIAL REFUND 30.00 -> effective 70.00 (购物日用)
    #   Alipay quick-pay: 55.00 (from 95555 attributedBody) -> effective 55.00 (支付宝快捷/未细分银行扣款)
    #   Unmatched cross-month refund: 20.00 -> deducted from net_expense total
    # Gross expense = 30 + 399 + 100 + 55 = 584.00
    # Effective expense sum = 30 + 0 + 70 + 55 = 155.00
    # Net expense = 155.00 - 20.00 (unmatched refund) = 135.00
    assert summary["totals"]["gross_expense"] == 584.0
    assert summary["totals"]["paired_refund_offset"] == 429.0
    assert summary["totals"]["unmatched_refund"] == 20.0
    assert summary["totals"]["net_expense"] == 135.0
    assert summary["totals"]["net_cashflow"] == 7865.0

    # Category totals MUST reflect post-refund effective spending only (Jacket 399 completely gone!)
    cat_map = {r["category"]: (r["amount"], r["count"]) for r in summary["expense_by_category"]}
    assert cat_map == {
        "购物日用": (70.0, 1),
        "支付宝快捷/未细分银行扣款": (55.0, 1),
        "餐饮": (30.0, 1),
    }

    # Self-transfers: 3000 (out) + 3000 (in) + 1500 (out) + 1500 (in) = 9000 total legs, 2 auto-pairs
    assert summary["counts"]["transfer"] == 4
    assert len(summary["transfer_pairs"]) == 2
    assert {tp["category"] for tp in summary["transfer_pairs"]} == {"本人账户互转", "信用卡还款"}

    # Refund audit
    assert summary["counts"]["full_refunded_expense"] == 1
    assert summary["counts"]["partial_refunded_expense"] == 1
    assert len(summary["refunded_pairs"]) == 2
    assert len(summary["unmatched_refunds"]) == 1
    assert summary["unmatched_refunds"][0]["amount"] == 20.0

    # 3-source stats & per-card latest balances
    assert summary["sources"]["dedup_merged_count"] == 1
    assert summary["sources"]["mac_sms_raw_count"] == 5
    bal_map = {(b["bank_name"], b["card_last4"]): b["balance"] for b in summary["card_balances"]}
    assert bal_map[("招商银行", "1122")] == 10415.0
    assert bal_map[("工商银行", "3344")] == 26000.0

    # 2. Default `ledger list` hides full-refunded Jacket, while `--include-refunded` shows it
    code, lst_default = _run_json(
        capsys,
        [
            "ledger",
            "list",
            "--since",
            "2027-01",
            "--type",
            "expense",
            "--config",
            str(cfg_file),
            "--rules",
            str(rules_file),
            "--sms-db",
            str(sms_db),
            "--json",
        ],
    )
    assert code == 0
    assert lst_default["hidden_full_refunded"] == 1
    assert lst_default["count"] == 3
    merchants_default = {e["merchant"] for e in lst_default["entries"]}
    assert "优衣库官方旗舰店" not in merchants_default
    coffee = next(e for e in lst_default["entries"] if e["merchant"] == "星巴克咖啡")
    assert coffee["merged_sources"] == ["wechat_pay", "mac_sms"]
    assert coffee["balance_after"] == 14970.0

    code, lst_all = _run_json(
        capsys,
        [
            "ledger",
            "list",
            "--since",
            "2027-01",
            "--type",
            "expense",
            "--include-refunded",
            "--config",
            str(cfg_file),
            "--rules",
            str(rules_file),
            "--sms-db",
            str(sms_db),
            "--json",
        ],
    )
    assert code == 0
    assert lst_all["count"] == 4
    jacket = next(e for e in lst_all["entries"] if e["merchant"] == "优衣库官方旗舰店")
    assert jacket["refund_status"] == "full_refund"
    assert jacket["effective_amount"] == 0.0

def test_sms_false_positive_rejection_and_regression_cases() -> None:
    """Verify marketing, limit, activation, pre-auth, hotline/percentage numbers, and disclaimers never pollute ledger."""
    ts = int(dt.datetime(2027, 1, 15, 12, 0, 0).timestamp())

    # 1. Hotline number (95559) & 100% marketing SMS must be rejected
    assert (
        parse_bank_sms_text(
            "【交通银行】月月有礼！领取1元云网券，可用于商户出示付款码使用，详询95559，拒收请回复R。",
            "1069000095559",
            ts,
            101,
        )
        is None
    )
    assert (
        parse_bank_sms_text(
            "【交通银行】免费赢1-88元消费红包，100%有奖！参与活动，详询95559，拒收请回复R。",
            "1069000095559",
            ts,
            102,
        )
        is None
    )
    # 2. Card limit / non-counter daily limit / Apple Pay activation notices must be rejected
    assert (
        parse_bank_sms_text(
            "【招商银行】尊敬的客户，您的万事达借记卡1122境外POS免密支付每日交易上限为人民币2000.00元。",
            "95555",
            ts,
            103,
        )
        is None
    )
    assert (
        parse_bank_sms_text(
            "【招商银行】尊敬的客户，已将您开立的尾号1122账户的非柜面渠道支出限额设置为日限额50000.00元。",
            "95555",
            ts,
            104,
        )
        is None
    )
    assert (
        parse_bank_sms_text(
            "【招商银行】您尾号为0009的一闪通（Apple Pay）已启用，将直接沿用尾号1122一卡通的资金及密码。",
            "95555",
            ts,
            105,
        )
        is None
    )
    assert (
        parse_bank_sms_text(
            "【招商银行】尊敬的客户，持万事达借记卡境外消费享笔笔0.5%汇率补贴！",
            "95555",
            ts,
            106,
        )
        is None
    )
    # 3. Pre-authorization hold must be rejected (only settled charge counts)
    assert (
        parse_bank_sms_text(
            "【招商银行】您绑定在Apple Pay上的账户1122（设备卡号0099）于01月05日18:44在DemoCinema预授权冻结HKD110.00（人民币93.72），请留意后续扣款通知",
            "95555",
            ts,
            107,
        )
        is None
    )
    # 4. Settled Apple Pay charge must parse cleanly & extract merchant (NOT classify as Apple electronics)
    settled = parse_bank_sms_text(
        "【招商银行】您绑定在Apple Pay上的账户1122（设备卡号0099）于01月06日16:57在AlipayHK*Multiplex Cinema完成扣款人民币93.72",
        "95555",
        ts,
        108,
    )
    assert settled is not None
    assert settled["amount"] == 93.72
    assert settled["card_last4"] == "1122"
    assert "Multiplex Cinema" in settled["merchant"]

    # 5. Conditional disclaimer "如汇款信息有误，银行将退回处理" must NOT flip incoming transfer into refund
    incoming = parse_bank_sms_text(
        "DemoSender向您尾号3344的账户汇入10000.00元，如汇款信息有误，银行将退回处理。【工商银行】",
        "95588",
        ts,
        109,
    )
    assert incoming is not None
    assert incoming["raw_flow"] == "income"
    assert incoming["amount"] == 10000.0

    # 6. Pending uncredited transfer notice must be rejected
    assert (
        parse_bank_sms_text(
            "DemoSender向您汇款10,000.00元，款项尚未入账，请在2027年01月10日24:00前回复确认收款。【工商银行】",
            "95588",
            ts,
            110,
        )
        is None
    )
