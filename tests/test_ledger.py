"""Unit & CLI tests for zero-manual personal ledger (wechat-cli ledger)."""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import sqlite3
import stat
from pathlib import Path

import zstandard

from wechat_cli.cli import main
from wechat_cli.db import md5_hex
from wechat_cli.ledger import (
    init_ledger_rules,
    load_ledger_rules,
    parse_bank_biz_alert,
    resolve_ledger_time_range,
)

WECHAT_PAY_ID = "gh_3dfda90e39d6"


def _run_json(capsys, argv: list[str]) -> tuple[int, dict]:
    code = main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


def _make_template_xml(
    title: str,
    fields: dict[str, str],
    topline_key: str = "",
    topline_val: str = "",
    first_data: str = "",
    display_name: str = "",
) -> str:
    lines_xml = "".join(
        f"<line><key><word>{k}</word></key><value><word>{v}</word></value></line>"
        for k, v in fields.items()
    )
    topline_xml = (
        f"<topline><key><word>{topline_key}</word></key><value><word>{topline_val}</word></value></topline>"
        if (topline_key or topline_val)
        else ""
    )
    return (
        f"<msg><appmsg><title>{title}</title><mmreader>"
        f"<template_header><title>{title}</title><display_name>{display_name}</display_name>"
        f"<first_data>{first_data}</first_data></template_header>"
        f"<template_detail><line_content>{topline_xml}<lines>{lines_xml}</lines></line_content></template_detail>"
        f"</mmreader></appmsg></msg>"
    )


def _create_msg_table(conn: sqlite3.Connection, username: str) -> str:
    tname = f"Msg_{md5_hex(username)}"
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {tname} (
            local_id INTEGER PRIMARY KEY AUTOINCREMENT,
            server_id INTEGER,
            local_type INTEGER,
            sort_seq INTEGER,
            real_sender_id INTEGER,
            create_time INTEGER,
            status INTEGER,
            upload_status INTEGER,
            download_status INTEGER,
            server_seq INTEGER,
            origin_source INTEGER,
            source TEXT,
            message_content TEXT,
            compress_content TEXT,
            packed_info_data BLOB,
            WCDB_CT_message_content INTEGER DEFAULT 0,
            WCDB_CT_source INTEGER DEFAULT 0
        )
        """
    )
    return tname


def test_resolve_ledger_time_range() -> None:
    ref = dt.datetime(2027, 2, 15, 12, 0, 0)

    s1, u1, lbl1 = resolve_ledger_time_range("this-month", None, now=ref)
    assert lbl1 == "this-month"
    assert dt.datetime.fromtimestamp(s1) == dt.datetime(2027, 2, 1, 0, 0, 0)
    assert dt.datetime.fromtimestamp(u1) == dt.datetime(2027, 2, 28, 23, 59, 59)

    s2, u2, lbl2 = resolve_ledger_time_range("last-month", None, now=ref)
    assert lbl2 == "last-month"
    assert dt.datetime.fromtimestamp(s2) == dt.datetime(2027, 1, 1, 0, 0, 0)
    assert dt.datetime.fromtimestamp(u2) == dt.datetime(2027, 1, 31, 23, 59, 59)

    s3, u3, lbl3 = resolve_ledger_time_range("2027-01", None, now=ref)
    assert lbl3 == "2027-01"
    assert dt.datetime.fromtimestamp(s3) == dt.datetime(2027, 1, 1, 0, 0, 0)
    assert dt.datetime.fromtimestamp(u3) == dt.datetime(2027, 1, 31, 23, 59, 59)


def test_parse_bank_biz_alert_major_banks() -> None:
    # 1. CMB debit alert with Alipay quick-pay and balance
    cmb_rec = {
        "kind": "template",
        "account": "biz_cmb_demo",
        "account_name": "招商银行",
        "local_id": 101,
        "server_id": 90101,
        "create_time": 1798800000,
        "title": "交易提醒",
        "first_data": "您尾号1122的招商银行储蓄卡发生一笔交易",
        "topline_key": "",
        "topline_value": "",
        "fields": {
            "交易时间": "2027-01-05 12:30:00",
            "交易类型": "支付宝快捷支付",
            "交易金额": "人民币68.00元",
            "账户余额": "12345.67元",
        },
    }
    parsed = parse_bank_biz_alert(cmb_rec)
    assert parsed is not None
    assert parsed["bank_name"] == "招商银行"
    assert parsed["card_last4"] == "1122"
    assert parsed["amount"] == 68.0
    assert parsed["raw_flow"] == "expense"
    assert parsed["channel"] == "alipay"
    assert parsed["balance_after"] == 12345.67

    # 2. ICBC salary income alert
    icbc_rec = {
        "kind": "template",
        "account": "biz_icbc_demo",
        "account_name": "中国工商银行客户服务",
        "local_id": 102,
        "server_id": 90102,
        "create_time": 1798803600,
        "title": "动账提醒",
        "first_data": "您尾号3344的账户入账",
        "topline_key": "",
        "topline_value": "",
        "fields": {
            "交易时间": "2027-01-05 13:30:00",
            "交易类型": "工资代发入账",
            "交易金额": "+8500.00元",
            "可用余额": "20845.67元",
        },
    }
    parsed_inc = parse_bank_biz_alert(icbc_rec)
    assert parsed_inc is not None
    assert parsed_inc["bank_name"] == "工商银行"
    assert parsed_inc["card_last4"] == "3344"
    assert parsed_inc["raw_flow"] == "income"
    assert parsed_inc["amount"] == 8500.0
    assert parsed_inc["balance_after"] == 20845.67

    # 3. Non-transaction bank service survey must be ignored
    survey = {
        "kind": "template",
        "account": "biz_icbc_demo",
        "account_name": "中国工商银行客户服务",
        "local_id": 103,
        "server_id": 90103,
        "create_time": 1798807200,
        "title": "服务评价通知",
        "fields": {"服务类型": "电话银行", "时间": "2027-01-05 14:00:00"},
    }
    assert parse_bank_biz_alert(survey) is None


def test_ledger_end_to_end_dedup_transfer_refund_rules_and_csv(
    capsys, tmp_path: Path
) -> None:
    """Full end-to-end test covering:
    - WeChat Pay + Bank Biz cross-source dedup (±180s + exact amount + card)
    - Keeping WeChat Pay exact merchant & filling Bank Biz card balance
    - Strict transfer separation (WeChat balance withdrawal, Lingqiantong, credit card repayment, custom self rule)
    - Refund net expense deduction
    - Alipay quick-pay & Apple Pay & salary income from Bank Biz
    - Custom 0600 ledger_rules.json overrides & CSV export
    """
    base = tmp_path / "decrypted"
    for sub in ("contact", "session", "message"):
        (base / sub).mkdir(parents=True)

    cctx = zstandard.ZstdCompressor()

    # contact.db
    with sqlite3.connect(base / "contact" / "contact.db") as conn:
        conn.execute(
            "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, local_type INTEGER, alias TEXT, encrypt_username TEXT, flag INTEGER, delete_flag INTEGER, verify_flag INTEGER, remark TEXT, nick_name TEXT)"
        )
        conn.execute("CREATE TABLE stranger AS SELECT * FROM contact WHERE 0")
        conn.executemany(
            "INSERT INTO contact VALUES (?, ?, 1, '', '', 0, 0, 8, '', ?)",
            [
                (1, WECHAT_PAY_ID, "微信支付"),
                (2, "biz_cmb_bank", "招商银行"),
                (3, "biz_icbc_bank", "中国工商银行客户服务"),
            ],
        )

    # session.db
    with sqlite3.connect(base / "session" / "session.db") as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT PRIMARY KEY, type INTEGER, unread_count INTEGER, is_hidden INTEGER, summary TEXT, last_timestamp INTEGER, sort_timestamp INTEGER, last_msg_type INTEGER, last_msg_sender TEXT, last_sender_display_name TEXT)"
        )
        conn.execute("CREATE TABLE SessionNoContactInfoTable (username TEXT PRIMARY KEY, session_title TEXT)")

    # message_0.db (empty shard so doctor/store work)
    with sqlite3.connect(base / "message" / "message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")

    # biz_message_0.db with rich synthetic scenarios in 2027-01
    ts_base = int(dt.datetime(2027, 1, 10, 12, 0, 0).timestamp())
    with sqlite3.connect(base / "message" / "biz_message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (1, ?, 1)", (WECHAT_PAY_ID,))
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (2, 'biz_cmb_bank', 1)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (3, 'biz_icbc_bank', 1)")

        t_pay = _create_msg_table(conn, WECHAT_PAY_ID)
        pay_rows = [
            # 1) Coffee paid via CMB card *1122 -> will be deduplicated with CMB biz alert 30s later!
            (
                1,
                7001,
                ts_base,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "瑞幸咖啡"},
                    topline_key="使用招商银行储蓄卡(1122)支付",
                    topline_val="￥25.50",
                    display_name="瑞幸咖啡",
                ),
            ),
            # 2) Refund for coffee (10.50) -> net expense must deduct this!
            (
                2,
                7002,
                ts_base + 3600,
                _make_template_xml(
                    "退款到账通知",
                    {"商户名称": "瑞幸咖啡", "退款方式": "退回支付卡(招商银行1122)"},
                    topline_key="退款金额",
                    topline_val="￥10.50",
                ),
            ),
            # 3) Metro paid via WeChat balance (not on bank card)
            (
                3,
                7003,
                ts_base + 7200,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "地铁乘车码"},
                    topline_key="使用零钱支付",
                    topline_val="￥6.00",
                    display_name="地铁乘车码",
                ),
            ),
            # 4) WeChat Balance withdrawal -> MUST be classified as transfer (excluded from expense/income)
            (
                4,
                7004,
                ts_base + 10800,
                _make_template_xml(
                    "零钱提现到账",
                    {"提现银行": "招商银行储蓄卡(1122)"},
                    topline_key="提现金额",
                    topline_val="￥500.00",
                ),
            ),
            # 5) Lingqiantong transfer -> MUST be transfer
            (
                5,
                7005,
                ts_base + 14400,
                _make_template_xml(
                    "微信支付凭证",
                    {"商品详情": "零钱通转入"},
                    topline_key="使用招商银行储蓄卡(1122)支付",
                    topline_val="￥1000.00",
                    display_name="零钱通",
                ),
            ),
            # 6) Custom override merchant ("CampusPrintShop" -> 学习与资料)
            (
                6,
                7006,
                ts_base + 18000,
                _make_template_xml(
                    "微信支付凭证",
                    {"商户名称": "CampusPrintShop"},
                    topline_key="使用零钱支付",
                    topline_val="￥18.00",
                    display_name="CampusPrintShop",
                ),
            ),
            # 7) Non-transaction daily summary -> MUST be ignored
            (
                7,
                7007,
                ts_base + 21600,
                _make_template_xml(
                    "记账日报",
                    {"昨日支出": "￥99.00", "昨日入账": "￥0.00"},
                ),
            ),
        ]
        for lid, svrid, ts, xml_s in pay_rows:
            conn.execute(
                f"INSERT INTO {t_pay} VALUES (?, ?, ?, ?, 1, ?, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
                (lid, svrid, (5 << 32) | 49, lid, ts, cctx.compress(xml_s.encode())),
            )

        t_cmb = _create_msg_table(conn, "biz_cmb_bank")
        cmb_rows = [
            # A) Duplicate of WeChat Pay coffee (25.50, 30s later, same card 1122) -> MUST merge into 7001 and attach balance 9974.50!
            (
                1,
                8001,
                ts_base + 30,
                _make_template_xml(
                    "交易提醒",
                    {
                        "交易时间": "2027-01-10 12:00:30",
                        "交易类型": "财付通快捷支付",
                        "交易金额": "25.50元",
                        "账户余额": "9974.50元",
                    },
                    first_data="您尾号1122的招商银行储蓄卡消费",
                ),
            ),
            # B) Alipay quick-pay expense (not in WeChat Pay!) -> kept as standalone bank_biz expense
            (
                2,
                8002,
                ts_base + 5000,
                _make_template_xml(
                    "交易提醒",
                    {
                        "交易时间": "2027-01-10 13:23:20",
                        "交易类型": "支付宝快捷支付",
                        "交易金额": "50.00元",
                        "账户余额": "9924.50元",
                    },
                    first_data="您尾号1122的招商银行储蓄卡消费",
                ),
            ),
            # C) Credit card repayment -> MUST be transfer
            (
                3,
                8003,
                ts_base + 9000,
                _make_template_xml(
                    "交易提醒",
                    {
                        "交易时间": "2027-01-10 14:30:00",
                        "交易类型": "信用卡还款",
                        "交易金额": "800.00元",
                        "账户余额": "9124.50元",
                    },
                    first_data="您尾号1122的招商银行储蓄卡扣款",
                ),
            ),
            # D) Self-transfer between own cards detected via custom self_names rule ("DemoSelfName")
            (
                4,
                8004,
                ts_base + 12000,
                _make_template_xml(
                    "交易提醒",
                    {
                        "交易时间": "2027-01-10 15:20:00",
                        "交易类型": "跨行转出",
                        "对方户名": "DemoSelfName",
                        "交易金额": "2000.00元",
                        "账户余额": "7124.50元",
                    },
                    first_data="您尾号1122的招商银行储蓄卡转出",
                ),
            ),
        ]
        for lid, svrid, ts, xml_s in cmb_rows:
            conn.execute(
                f"INSERT INTO {t_cmb} VALUES (?, ?, ?, ?, 2, ?, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
                (lid, svrid, (5 << 32) | 49, lid, ts, cctx.compress(xml_s.encode())),
            )

        t_icbc = _create_msg_table(conn, "biz_icbc_bank")
        icbc_salary = _make_template_xml(
            "动账提醒",
            {
                "交易时间": "2027-01-10 16:00:00",
                "交易类型": "工资代发",
                "交易金额": "+6000.00元",
                "可用余额": "16000.00元",
            },
            first_data="您尾号3344的工商银行账户入账",
        )
        conn.execute(
            f"INSERT INTO {t_icbc} VALUES (1, 9001, ?, 1, 3, ?, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
            ((5 << 32) | 49, ts_base + 14400, cctx.compress(icbc_salary.encode())),
        )

    # Local 0600 rules file
    rules_file = tmp_path / "ledger_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "self_names": ["DemoSelfName"],
                "self_cards": ["1122", "3344"],
                "merchant_category_overrides": {"CampusPrintShop": "学习与资料"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.chmod(rules_file, 0o600)

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps({"db_dir": str(base)}), encoding="utf-8")
    os.chmod(cfg_file, 0o600)

    # 1. Summary check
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
            "--no-sms",
            "--json",
        ],
    )
    assert code == 0
    # Expenses: 25.50 (coffee merged) + 6.00 (metro) + 18.00 (print override) + 50.00 (alipay) = 99.50
    assert summary["totals"]["gross_expense"] == 99.5
    assert summary["totals"]["refund"] == 10.5
    assert summary["totals"]["net_expense"] == 89.0
    assert summary["totals"]["income"] == 6000.0
    assert summary["totals"]["net_cashflow"] == 5911.0
    # Transfers: 500 (withdrawal) + 1000 (lingqiantong) + 800 (credit card) + 2000 (self name) = 4300.0
    assert summary["totals"]["transfer"] == 4300.0
    assert summary["counts"] == {
        "total": 10,
        "expense": 4,
        "effective_expense": 4,
        "full_refunded_expense": 0,
        "partial_refunded_expense": 1,
        "income": 1,
        "transfer": 4,
        "refund": 1,
    }
    assert summary["sources"]["dedup_merged_count"] == 1

    exp_cats = {r["category"]: r["amount"] for r in summary["expense_by_category"]}
    assert exp_cats == {
        "支付宝快捷/未细分银行扣款": 50.0,
        "学习与资料": 18.0,
        "餐饮": 15.0,
        "交通出行": 6.0,
    }
    inc_cats = {r["category"]: r["amount"] for r in summary["income_by_category"]}
    assert inc_cats == {"工资薪酬": 6000.0}

    # Latest visible card balances from both banks
    bal_map = {(b["bank_name"], b["card_last4"]): b["balance"] for b in summary["card_balances"]}
    assert bal_map[("招商银行", "1122")] == 7124.5
    assert bal_map[("工商银行", "3344")] == 16000.0

    # 2. List check + merged record verification + CSV export
    csv_out = tmp_path / "jan_ledger.csv"
    code, listing = _run_json(
        capsys,
        [
            "ledger",
            "list",
            "--since",
            "2027-01",
            "--config",
            str(cfg_file),
            "--rules",
            str(rules_file),
            "--csv",
            str(csv_out),
            "--no-sms",
            "--json",
        ],
    )
    assert code == 0
    assert listing["count"] == 10
    coffee = next(e for e in listing["entries"] if e["merchant"] == "瑞幸咖啡" and e["flow_type"] == "expense")
    assert coffee["merged_sources"] == ["wechat_pay", "bank_biz"]
    assert coffee["balance_after"] == 9974.5
    assert coffee["card_last4"] == "1122"

    assert csv_out.is_file()
    with csv_out.open("r", encoding="utf-8-sig", newline="") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 10
    assert any(r["merged_sources"] == "wechat_pay+bank_biz" and r["merchant"] == "瑞幸咖啡" for r in csv_rows)

    # 3. Filter by --type transfer
    code, tlist = _run_json(
        capsys,
        [
            "ledger",
            "list",
            "--since",
            "2027-01",
            "--type",
            "transfer",
            "--config",
            str(cfg_file),
            "--rules",
            str(rules_file),
            "--no-sms",
            "--json",
        ],
    )
    assert code == 0
    assert tlist["count"] == 4
    assert all(e["flow_type"] == "transfer" for e in tlist["entries"])

    # 4. categories & rules init/show
    code, cats = _run_json(capsys, ["ledger", "categories", "--json"])
    assert code == 0
    assert "餐饮" in cats["flow_types"]["expense"]["categories"]
    assert "信用卡还款" in cats["flow_types"]["transfer"]["categories"]

    new_rules = tmp_path / "new_rules.json"
    code, init_res = _run_json(
        capsys, ["ledger", "rules", "init", "--rules", str(new_rules), "--json"]
    )
    assert code == 0
    assert init_res["exists"] is True
    assert init_res["mode_ok"] is True
    assert stat.S_IMODE(new_rules.stat().st_mode) == 0o600
    assert load_ledger_rules(new_rules).exists is True


def test_ledger_rules_permission_warning(tmp_path: Path) -> None:
    p = tmp_path / "loose_rules.json"
    init_ledger_rules(p)
    os.chmod(p, 0o644)
    loaded = load_ledger_rules(p)
    assert loaded.mode_ok is False
    assert any("chmod 600" in w for w in loaded.warnings)
