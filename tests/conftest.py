"""Synthetic decrypted WeChat 4.x SQLite database fixtures for wechat-cli tests.

All usernames, group IDs, app IDs, amounts, and texts in this file are strictly
synthetic placeholders and intentionally avoid matching WeChat AppID patterns.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import struct
from pathlib import Path

import pytest
import zstandard

WECHAT_PAY_ID = "gh_3dfda90e39d6"


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _varint((field_num << 3) | 2) + _varint(len(payload)) + payload


def _pb_varint(field_num: int, value: int) -> bytes:
    return _varint((field_num << 3) | 0) + _varint(value)


def make_voice_packed_info(transcript: str, nested: bool = True) -> bytes:
    """Build synthetic WeChat 4.x packed_info_data carrying a cached voice transcript."""
    inner = (
        _pb_varint(1, 2) + _pb_bytes(2, transcript.encode("utf-8"))
        if nested
        else transcript.encode("utf-8")
    )
    return _pb_varint(1, 13) + _pb_varint(2, 15) + _pb_bytes(5, inner)


def make_fmessage_detail(entries: list[tuple[str, int, int]]) -> bytes:
    """Build synthetic FMessageTable.fmessage_detail_buf_ protobuf."""
    chunks = []
    for text, ts, is_sender in entries:
        inner = (
            _pb_varint(1, 1001)
            + _pb_bytes(2, text.encode("utf-8"))
            + _pb_varint(3, ts)
            + _pb_varint(4, is_sender)
        )
        chunks.append(_pb_bytes(1, inner))
    return b"".join(chunks)


def make_opus_raw_v1(packets: list[bytes]) -> bytes:
    """Build a synthetic #!OPUS_RAW_V1 framed voice blob."""
    buf = bytearray(b"#!OPUS_RAW_V1")
    buf.extend(bytes([2, 1, 0]))
    for pkt in packets:
        buf.extend(struct.pack("<H", len(pkt)))
        buf.extend(pkt)
    return bytes(buf)


def _create_msg_table(conn: sqlite3.Connection, username: str) -> str:
    tname = f"Msg_{_md5(username)}"
    conn.execute(
        f"""
        CREATE TABLE {tname} (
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


@pytest.fixture()
def synthetic_db_dir(tmp_path: Path) -> Path:
    """Create a complete synthetic decrypted WeChat 4.x SQLite directory tree."""
    base = tmp_path / "decrypted"
    for sub in ("contact", "session", "message", "sns", "solitaire", "general", "favorite", "hardlink"):
        (base / sub).mkdir(parents=True, exist_ok=True)

    cctx = zstandard.ZstdCompressor()

    # 1. contact.db
    with sqlite3.connect(base / "contact" / "contact.db") as conn:
        conn.execute(
            """
            CREATE TABLE contact (
                id INTEGER PRIMARY KEY,
                username TEXT,
                local_type INTEGER,
                alias TEXT,
                encrypt_username TEXT,
                flag INTEGER,
                delete_flag INTEGER,
                verify_flag INTEGER,
                remark TEXT,
                nick_name TEXT
            )
            """
        )
        conn.execute("CREATE TABLE stranger AS SELECT * FROM contact WHERE 0")
        contacts = [
            (1, "user_alice", 1, "alice_id", "", 0, 0, 0, "Alice Remark", "Alice Nick"),
            (2, "user_bob", 1, "bob_id", "", 0, 0, 0, "", "Bob"),
            (3, "user_private", 1, "priv_id", "", 0, 0, 0, "Private Contact", "Private"),
            (4, "user_todo_only", 1, "todo_id", "", 0, 0, 0, "Todo Contact", "Todo"),
            (5, "room_study_001@chatroom", 2, "", "", 0, 0, 0, "", "Study Group"),
            (6, "biz_cloud_notify", 1, "", "", 0, 0, 8, "", "Cloud Billing"),
            (7, WECHAT_PAY_ID, 1, "", "", 0, 0, 8, "", "微信支付"),
        ]
        conn.executemany(
            "INSERT INTO contact VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", contacts
        )

    # 2. session.db
    with sqlite3.connect(base / "session" / "session.db") as conn:
        conn.execute(
            """
            CREATE TABLE SessionTable (
                username TEXT PRIMARY KEY,
                type INTEGER,
                unread_count INTEGER,
                is_hidden INTEGER,
                summary TEXT,
                last_timestamp INTEGER,
                sort_timestamp INTEGER,
                last_msg_type INTEGER,
                last_msg_sender TEXT,
                last_sender_display_name TEXT
            )
            """
        )
        conn.execute(
            "CREATE TABLE SessionNoContactInfoTable (username TEXT PRIMARY KEY, session_title TEXT)"
        )
        sessions = [
            ("user_alice", 0, 2, 0, "See you tomorrow at 9", 1735200500, 1735200500, 1, "user_alice", "Alice Remark"),
            ("room_study_001@chatroom", 0, 5, 0, "Bob: uploaded slides", 1735200400, 1735200400, 1, "user_bob", "Bob"),
            ("user_todo_only", 0, 1, 0, "Remember to pick up package", 1735200300, 1735200300, 1, "user_todo_only", "Todo Contact"),
            ("user_private", 0, 3, 0, "Secret chat", 1735200600, 1735200600, 1, "user_private", "Private Contact"),
            (WECHAT_PAY_ID, 0, 0, 0, "微信支付凭证", 1735200200, 1735200200, 49, WECHAT_PAY_ID, "微信支付"),
            ("biz_cloud_notify", 0, 0, 0, "账单提醒", 1735200100, 1735200100, 49, "biz_cloud_notify", "Cloud Billing"),
            ("user_hidden", 0, 0, 1, "Hidden session", 1735100000, 1735100000, 1, "user_hidden", "Hidden"),
        ]
        conn.executemany("INSERT INTO SessionTable VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", sessions)

    # 3. message_0.db
    with sqlite3.connect(base / "message" / "message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")
        for idx, uname in enumerate(
            ["user_alice", "user_bob", "user_private", "user_todo_only", "room_study_001@chatroom"],
            start=1,
        ):
            conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (?, ?, 1)", (idx, uname))

        t_alice = _create_msg_table(conn, "user_alice")
        link_xml = (
            "<msg><appmsg appid='demo_app_001'><title>Architecture Notes</title>"
            "<des>Design overview</des><type>5</type><url>https://example.com/notes</url>"
            "</appmsg></msg>"
        )
        file_xml = (
            "<msg><appmsg><title>report_2026.pdf</title><type>6</type>"
            "<appattach><totallen>2097152</totallen><fileext>pdf</fileext></appattach>"
            "</appmsg></msg>"
        )
        quote_xml = (
            "<msg><appmsg><title>Sounds good!</title><type>57</type>"
            "<refermsg><type>1</type><svrid>1001</svrid><displayname>Alice Remark</displayname>"
            "<content>Shall we meet at 9?</content></refermsg></appmsg></msg>"
        )
        transfer_xml = (
            "<msg><appmsg><title>微信转账</title><type>2000</type>"
            "<wcpayinfo><feedesc>￥88.50</feedesc><paysubtype>3</paysubtype>"
            "<pay_memo>Dinner split</pay_memo><transferid>tr_001</transferid></wcpayinfo>"
            "</appmsg></msg>"
        )
        redpacket_xml = (
            "<msg><appmsg><title>微信红包</title><type>2001</type>"
            "<wcpayinfo><sendertitle>Happy New Year</sendertitle><scenetext>恭喜发财</scenetext>"
            "<paymsgid>rp_001</paymsgid></wcpayinfo></appmsg></msg>"
        )
        miniprogram_xml = (
            "<msg><appmsg><title>Order Tracking</title><type>33</type>"
            "<sourcedisplayname>DemoExpress</sourcedisplayname>"
            "<weappinfo><username>gh_demo_miniapp</username><pagepath>pages/order/index</pagepath>"
            "</weappinfo></appmsg></msg>"
        )
        location_xml = (
            "<msg><location x='39.98' y='116.35' cityname='Beijing' "
            "poiname='Central Library' label='37 Xueyuan Rd'/></msg>"
        )
        record_xml = (
            "<msg><appmsg><title>Chat History</title><type>19</type><des>2 items</des>"
            "<recorditem><![CDATA[<recordinfo><datalist>"
            "<dataitem datatype='1'><sourcename>Alice</sourcename><sourcetime>10:00</sourcetime><datadesc>Hello</datadesc></dataitem>"
            "<dataitem datatype='1'><sourcename>Bob</sourcename><sourcetime>10:01</sourcetime><datadesc>World</datadesc></dataitem>"
            "</datalist></recordinfo>]]></recorditem></appmsg></msg>"
        )
        voice_xml = "<msg><voicemsg voicelength='4500' voiceformat='4'/></msg>"

        alice_rows = [
            (1, 1001, 1, 1, 1, 1735200001, 0, 0, 0, 0, 0, "", "Shall we meet at 9?", "", None, 0, 0),
            (2, 1002, (5 << 32) | 49, 2, 1, 1735200010, 0, 0, 0, 0, 0, "", cctx.compress(link_xml.encode()), "", None, 4, 0),
            (3, 1003, (6 << 32) | 49, 3, 1, 1735200020, 0, 0, 0, 0, 0, "", cctx.compress(file_xml.encode()), "", None, 4, 0),
            (4, 1004, (57 << 32) | 49, 4, 2, 1735200030, 0, 0, 0, 0, 0, "", cctx.compress(quote_xml.encode()), "", None, 4, 0),
            (5, 1005, (2000 << 32) | 49, 5, 1, 1735200040, 0, 0, 0, 0, 0, "", cctx.compress(transfer_xml.encode()), "", None, 4, 0),
            (6, 1006, (2001 << 32) | 49, 6, 1, 1735200050, 0, 0, 0, 0, 0, "", redpacket_xml, "", None, 0, 0),
            (7, 1007, (33 << 32) | 49, 7, 1, 1735200060, 0, 0, 0, 0, 0, "", miniprogram_xml, "", None, 0, 0),
            (8, 1008, 48, 8, 1, 1735200070, 0, 0, 0, 0, 0, "", location_xml, "", None, 0, 0),
            (9, 1009, (19 << 32) | 49, 9, 1, 1735200080, 0, 0, 0, 0, 0, "", record_xml, "", None, 0, 0),
            (10, 1010, 34, 10, 1, 1735200090, 0, 0, 0, 0, 0, "", voice_xml, "", make_voice_packed_info("明天九点楼下见"), 0, 0),
        ]
        conn.executemany(
            f"INSERT INTO {t_alice} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", alice_rows
        )

        # Group table with sender prefix
        t_group = _create_msg_table(conn, "room_study_001@chatroom")
        conn.execute(
            f"INSERT INTO {t_group} VALUES (1, 2001, 1, 1, 2, 1735200400, 0, 0, 0, 0, 0, '', 'user_bob:\nUploaded calculus slides', '', NULL, 0, 0)"
        )

        # Private excluded chat
        t_priv = _create_msg_table(conn, "user_private")
        conn.execute(
            f"INSERT INTO {t_priv} VALUES (1, 3001, 1, 1, 3, 1735200600, 0, 0, 0, 0, 0, '', 'UniqueSecretToken999', '', NULL, 0, 0)"
        )

        # Todo-only chat
        t_todo = _create_msg_table(conn, "user_todo_only")
        conn.execute(
            f"INSERT INTO {t_todo} VALUES (1, 4001, 1, 1, 4, 1735200300, 0, 0, 0, 0, 0, '', 'Remember to pick up package', '', NULL, 0, 0)"
        )

    # 4. biz_message_0.db
    with sqlite3.connect(base / "message" / "biz_message_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY, is_session INTEGER)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (1, ?, 1)", (WECHAT_PAY_ID,))
        conn.execute("INSERT INTO Name2Id (rowid, user_name, is_session) VALUES (2, 'biz_cloud_notify', 1)")

        t_pay = _create_msg_table(conn, WECHAT_PAY_ID)
        pay_expense_xml = """<msg><appmsg><title>微信支付凭证</title><mmreader>
          <template_header><title>微信支付凭证</title><transaction_id>tx_exp_001</transaction_id></template_header>
          <template_detail><line_content>
            <topline><key><word>使用储蓄卡支付</word></key><value><word>￥42.50</word></value></topline>
            <lines>
              <line><key><word>商户名称</word></key><value><word>Campus Cafe</word></value></line>
              <line><key><word>商品详情</word></key><value><word>Latte</word></value></line>
            </lines>
          </line_content></template_detail>
        </mmreader></appmsg></msg>"""

        pay_refund_xml = """<msg><appmsg><title>退款到账通知</title><mmreader>
          <template_header><title>退款到账通知</title><transaction_id>tx_ref_002</transaction_id></template_header>
          <template_detail><line_content>
            <topline><key><word>退款金额</word></key><value><word>￥12.50</word></value></topline>
            <lines>
              <line><key><word>商户名称</word></key><value><word>Campus Cafe</word></value></line>
              <line><key><word>退款方式</word></key><value><word>退回原支付方式</word></value></line>
            </lines>
          </line_content></template_detail>
        </mmreader></appmsg></msg>"""

        pay_income_xml = """<msg><appmsg><title>收款到账通知</title><mmreader>
          <template_header><title>收款到账通知</title><transaction_id>tx_inc_003</transaction_id></template_header>
          <template_detail><line_content>
            <topline><key><word>收款金额</word></key><value><word>￥100.00</word></value></topline>
            <lines>
              <line><key><word>付款方</word></key><value><word>Demo Partner</word></value></line>
            </lines>
          </line_content></template_detail>
        </mmreader></appmsg></msg>"""

        conn.executemany(
            f"INSERT INTO {t_pay} VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, 5001, (5 << 32) | 49, 1, 1, 1735200100, 0, 0, 0, 0, 0, "", cctx.compress(pay_expense_xml.encode()), "", None, 4, 0),
                (2, 5002, (5 << 32) | 49, 2, 1, 1735200200, 0, 0, 0, 0, 0, "", cctx.compress(pay_refund_xml.encode()), "", None, 4, 0),
                (3, 5003, (5 << 32) | 49, 3, 1, 1735200250, 0, 0, 0, 0, 0, "", cctx.compress(pay_income_xml.encode()), "", None, 4, 0),
            ],
        )

        t_biz = _create_msg_table(conn, "biz_cloud_notify")
        biz_card_xml = """<msg><appmsg><title>服务器到期提醒</title><mmreader>
          <template_header><title>服务器到期提醒</title><first_data>您的实例即将到期</first_data></template_header>
          <template_detail><line_content>
            <lines>
              <line><key><word>实例名称</word></key><value><word>demo-vps-sg</word></value></line>
              <line><key><word>到期时间</word></key><value><word>2027-01-15</word></value></line>
            </lines>
          </line_content></template_detail>
        </mmreader></appmsg></msg>"""
        conn.execute(
            f"INSERT INTO {t_biz} VALUES (1, 6001, (5 << 32) | 49, 1, 2, 1735200150, 0, 0, 0, 0, 0, '', ?, '', NULL, 4, 0)",
            (cctx.compress(biz_card_xml.encode()),),
        )

    # 5. media_0.db
    with sqlite3.connect(base / "message" / "media_0.db") as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'user_alice')")
        conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (2, 'user_private')")
        conn.execute(
            "CREATE TABLE VoiceInfo (chat_name_id INTEGER, create_time INTEGER, local_id INTEGER, svr_id INTEGER, voice_data BLOB, data_index TEXT DEFAULT '0')"
        )
        conn.execute(
            "INSERT INTO VoiceInfo VALUES (1, 1735200090, 10, 1010, ?, '0')",
            (make_opus_raw_v1([b"\xb8\x01\x02\x03", b"\xb8\x04\x05\x06"]),),
        )
        conn.execute(
            "INSERT INTO VoiceInfo VALUES (1, 1735200095, 11, 1011, ?, '0')",
            (b"\x02#!SILK_V3\x0c\x00dummy",),
        )
        conn.execute(
            "INSERT INTO VoiceInfo VALUES (2, 1735200605, 1, 3002, ?, '0')",
            (make_opus_raw_v1([b"\xb8\x09\x09"]),),
        )

    # 6. sns.db
    with sqlite3.connect(base / "sns" / "sns.db") as conn:
        conn.execute("CREATE TABLE SnsTimeLine (tid INTEGER PRIMARY KEY DESC, user_name TEXT, content TEXT, pack_info_buf TEXT)")
        conn.execute(
            """
            CREATE TABLE SnsMessage_tmp3 (
                local_id INTEGER PRIMARY KEY AUTOINCREMENT,
                create_time INTEGER,
                type INTEGER,
                feed_id INTEGER,
                is_unread INTEGER,
                from_username TEXT,
                from_nickname TEXT,
                to_username TEXT,
                to_nickname TEXT,
                content TEXT,
                del_status INTEGER
            )
            """
        )
        moment_xml = """<SnsDataItem>
          <TimelineObject>
            <createTime>1735200300</createTime>
            <contentDesc>Great hiking day!</contentDesc>
            <location city="Beijing" poiName="Fragrant Hills" poiAddress="Haidian"/>
            <ContentObject>
              <type>3</type>
              <title>Trail Map</title>
              <contentUrl>https://example.com/trail</contentUrl>
              <mediaList><media/><media/></mediaList>
              <finderFeed><nickname>OutdoorLab</nickname><desc>Autumn ridge walk</desc></finderFeed>
            </ContentObject>
          </TimelineObject>
          <LocalExtraInfo>
            <like_user_list><user_comment><username>user_bob</username><nickname>Bob</nickname><b_deleted>0</b_deleted></user_comment></like_user_list>
            <comment_user_list><user_comment><username>user_bob</username><nickname>Bob</nickname><content>Nice view!</content><create_time>1735200350</create_time><b_deleted>0</b_deleted></user_comment></comment_user_list>
          </LocalExtraInfo>
        </SnsDataItem>"""
        priv_moment = "<SnsDataItem><TimelineObject><createTime>1735200399</createTime><contentDesc>Hidden moment</contentDesc></TimelineObject></SnsDataItem>"
        conn.execute("INSERT INTO SnsTimeLine VALUES (9001, 'user_alice', ?, '')", (moment_xml,))
        conn.execute("INSERT INTO SnsTimeLine VALUES (9002, 'user_private', ?, '')", (priv_moment,))

        conn.execute(
            "INSERT INTO SnsMessage_tmp3 VALUES (1, 1735200360, 1, 9001, 1, 'user_bob', 'Bob', 'user_alice', 'Alice', '', 0)"
        )
        conn.execute(
            "INSERT INTO SnsMessage_tmp3 VALUES (2, 1735200370, 2, 9001, 0, 'user_bob', 'Bob', 'user_alice', 'Alice', 'Awesome photos!', 0)"
        )
        conn.execute(
            "INSERT INTO SnsMessage_tmp3 VALUES (3, 1735200380, 1, 9002, 1, 'user_private', 'Private', 'user_alice', 'Alice', '', 0)"
        )

    # 7. solitaire.db
    with sqlite3.connect(base / "solitaire" / "solitaire.db") as conn:
        stbl = f"Solitaire_{_md5('room_study_001@chatroom')}"
        conn.execute(
            f"CREATE TABLE {stbl} (header TEXT, footer TEXT, content TEXT, solitaire_string TEXT, active_time INTEGER)"
        )
        conn.execute(
            f"INSERT INTO {stbl} VALUES ('Weekend Badminton', '', '1. Alice\n2. Bob', '1. Alice\n2. Bob', 1735200450)"
        )
        # Also create a Fold table that must be ignored
        conn.execute(
            f"CREATE TABLE SolitaireFold_{_md5('room_study_001@chatroom')} (front_content TEXT)"
        )

    # 8. general.db (FMessageTable with binary protobuf in TEXT column)
    with sqlite3.connect(base / "general" / "general.db") as conn:
        conn.execute(
            """
            CREATE TABLE FMessageTable (
                user_name_ TEXT,
                type_ INTEGER,
                timestamp_ INTEGER,
                encrypt_user_name_ TEXT,
                content_ TEXT,
                is_sender_ INTEGER,
                ticket_ TEXT,
                scene_ INTEGER,
                fmessage_detail_buf_ TEXT,
                remark_ TEXT,
                label_ids_ TEXT
            )
            """
        )
        # Include non-UTF8 bytes in fmessage_detail_buf_ to prove text_factory=bytes handles it
        raw_pb = make_fmessage_detail([("Hi, I am from the study group", 1735200111, 0)]) + b"\x80\xff"
        conn.execute(
            "INSERT INTO FMessageTable VALUES (?, 37, 1735200111, '', 'Hi, I am from the study group', 0, '', 14, ?, 'New Classmate', '')",
            ("user_new_01", raw_pb),
        )
        conn.execute(
            "INSERT INTO FMessageTable VALUES (?, 37, 1735200120, '', 'Hello there', 1, '', 3, ?, '', '')",
            ("user_new_02", make_fmessage_detail([("Hello there", 1735200120, 1)])),
        )

    # 9. favorite.db (rich items + tags + excluded user item)
    with sqlite3.connect(base / "favorite" / "favorite.db") as conn:
        conn.execute(
            """
            CREATE TABLE fav_db_item (
                local_id INTEGER PRIMARY KEY,
                type INTEGER,
                update_time INTEGER,
                content TEXT,
                fromusr TEXT,
                realchatname TEXT
            )
            """
        )
        conn.execute("CREATE TABLE fav_tag_db_item (local_id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("CREATE TABLE fav_bind_tag_db_item (tag_local_id INTEGER, fav_local_id INTEGER)")
        conn.execute("INSERT INTO fav_tag_db_item VALUES (1, 'algorithms')")
        conn.execute("INSERT INTO fav_bind_tag_db_item VALUES (1, 1)")
        conn.execute(
            "INSERT INTO fav_db_item VALUES (1, 5, 1735200500, ?, 'user_alice', 'user_alice')",
            (
                "<favitem><title>Graph Theory Paper</title><source><link>https://example.com/graph</link></source></favitem>",
            ),
        )
        conn.execute(
            "INSERT INTO fav_db_item VALUES (2, 18, 1735200450, ?, 'user_bob', 'room_study_001@chatroom')",
            (
                "<favitem><title>Study Note</title><datalist><dataitem><datadesc>Review DP problems</datadesc></dataitem></datalist></favitem>",
            ),
        )
        conn.execute(
            "INSERT INTO fav_db_item VALUES (3, 1, 1735200600, '<favitem><desc>Secret Fav</desc></favitem>', 'user_private', 'user_private')"
        )

    # 10. message_fts.db (FTS5 shadow tables for fast multi-word search)
    with sqlite3.connect(base / "message" / "message_fts.db") as conn:
        conn.execute("CREATE TABLE name2id (username TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO name2id (rowid, username) VALUES (1, 'user_alice')")
        conn.execute("INSERT INTO name2id (rowid, username) VALUES (2, 'user_bob')")
        conn.execute("INSERT INTO name2id (rowid, username) VALUES (3, 'user_private')")
        conn.execute("INSERT INTO name2id (rowid, username) VALUES (4, 'room_study_001@chatroom')")
        conn.execute(
            "CREATE TABLE message_fts_v4_0_content (id INTEGER PRIMARY KEY, c0, c1, c2, c3, c4, c5, c6)"
        )
        conn.executemany(
            "INSERT INTO message_fts_v4_0_content VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "Shall we meet at 9?", 1, 1, 1, 1, 1, 1735200001),
                (2, "report_2026.pdf", 3, 3, (6 << 32) | 49, 1, 1, 1735200020),
                (3, "Uploaded calculus slides", 1, 1, 1, 4, 2, 1735200400),
                (4, "UniqueSecretToken999", 1, 1, 1, 3, 3, 1735200600),
                (5, "明天九点楼下见", 10, 10, 34, 1, 1, 1735200090),
            ],
        )

    # 11. hardlink.db (files & images)
    with sqlite3.connect(base / "hardlink" / "hardlink.db") as conn:
        conn.execute("CREATE TABLE dir2id (username TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO dir2id (rowid, username) VALUES (1, '2026-12')")
        conn.execute("INSERT INTO dir2id (rowid, username) VALUES (2, ?)", (_md5("user_alice"),))
        conn.execute("INSERT INTO dir2id (rowid, username) VALUES (3, ?)", (_md5("user_private"),))
        conn.execute(
            """
            CREATE TABLE file_hardlink_info_v4 (
                _rowid_ INTEGER PRIMARY KEY,
                md5 TEXT,
                file_name TEXT,
                file_size INTEGER,
                modify_time INTEGER,
                dir1 INTEGER,
                dir2 INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE image_hardlink_info_v4 (
                _rowid_ INTEGER PRIMARY KEY,
                md5 TEXT,
                file_name TEXT,
                file_size INTEGER,
                modify_time INTEGER,
                dir1 INTEGER,
                dir2 INTEGER
            )
            """
        )
        conn.execute(
            "INSERT INTO file_hardlink_info_v4 VALUES (1, 'md5file001', 'lecture_notes.pdf', 102400, 1735200500, 1, 0)"
        )
        conn.execute(
            "INSERT INTO image_hardlink_info_v4 VALUES (10, 'md5img001', 'sample_photo.dat', 4096, 1735200510, 2, 1)"
        )
        conn.execute(
            "INSERT INTO image_hardlink_info_v4 VALUES (11, 'md5img002', 'private_photo.dat', 4096, 1735200520, 3, 1)"
        )

    return base


@pytest.fixture()
def privacy_config_file(tmp_path: Path, synthetic_db_dir: Path) -> Path:
    """Create a 0600 privacy config file referencing synthetic_db_dir."""
    cfg_path = tmp_path / "config.json"
    cfg_data = {
        "db_dir": str(synthetic_db_dir),
        "excluded_chats": ["user_private"],
        "todo_only_chats": ["user_todo_only"],
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return cfg_path
