"""Unit & CLI tests for structured solitaire XML parsing and recursive merge-forward expansion."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from wechat_cli.cli import main
from wechat_cli.db import md5_hex
from wechat_cli.parsers import (
    MAX_RECORD_DEPTH,
    parse_message,
    parse_solitaire_record,
)


def _run_cli(capsys, argv: list[str]) -> tuple[int, str]:
    code = main(argv)
    return code, capsys.readouterr().out


def test_parse_solitaire_xml_structured_fields() -> None:
    xml_str = """<solitaire>
      <sid>sol_2026_001</sid>
      <au>user_alice</au>
      <tt>Weekend Hike</tt>
      <ex>Name + Time</ex>
      <s>.</s>
      <hrt>1</hrt>
      <loss>0</loss>
      <content>
        <s>2</s>
        <i><u>user_alice</u><c>Alice Saturday</c><r>19-14</r><s>.</s><t>1735200100</t><h>0</h></i>
        <i><u>user_bob</u><c>Bob Saturday</c><r>36-12</r><s>.</s><t>1735200200</t><h>0</h></i>
      </content>
    </solitaire>"""

    parsed = parse_solitaire_record(
        header="#接龙\nWeekend Hike Sign-up\nMeet at North Gate at 8am",
        footer="Please confirm by Friday",
        content="#接龙\nWeekend Hike Sign-up\n1. Alice Saturday\n2. Bob Saturday",
        solitaire_string=xml_str,
    )

    assert parsed["sid"] == "sol_2026_001"
    assert parsed["creator"] == "user_alice"
    assert parsed["title"] == "Weekend Hike Sign-up"
    assert "Meet at North Gate at 8am" in parsed["desc"]
    assert parsed["footer"] == "Please confirm by Friday"
    assert parsed["item_count"] == 2
    assert parsed["items"][0] == {
        "index": 1,
        "content": "Alice Saturday",
        "participant": "user_alice",
        "timestamp": 1735200100,
    }
    assert parsed["items"][1]["index"] == 2
    assert parsed["items"][1]["participant"] == "user_bob"
    assert parsed["entries"] == ["1. Alice Saturday", "2. Bob Saturday"]
    # Ensure zero raw XML ever leaks into entries or items
    assert all("<" not in e and ">" not in e for e in parsed["entries"])


def test_parse_solitaire_appmsg_wrapper_and_sub53() -> None:
    msg_xml = """<msg><appmsg><type>53</type>
      <title>#接龙\nLunch Order\n1. Noodles\n2. Rice Bowl</title>
      <solitaire_info><![CDATA[<solitaire><sid>sol_msg_53</sid><au>user_alice</au><content>
        <i><u>user_alice</u><c>Noodles</c><t>1735200300</t></i>
        <i><u>user_bob</u><c>Rice Bowl</c><t>1735200310</t></i>
      </content></solitaire>]]></solitaire_info>
    </appmsg></msg>"""

    msg = parse_message((53 << 32) | 49, msg_xml)
    assert msg.kind == "solitaire"
    assert "Lunch Order" in msg.summary
    assert "(2条)" in msg.summary
    assert msg.extra["sid"] == "sol_msg_53"
    assert msg.extra["item_count"] == 2
    assert msg.extra["items"][0]["content"] == "Noodles"


def test_parse_solitaire_plain_text_fallback() -> None:
    parsed = parse_solitaire_record(
        header="#接龙\nBook Club",
        footer="",
        content="1. Chapter 1\n2. Chapter 2",
        solitaire_string="",
    )
    assert parsed["title"] == "Book Club"
    assert parsed["item_count"] == 2
    assert parsed["items"][0]["content"] == "Chapter 1"
    assert parsed["items"][1]["index"] == 2


def test_recursive_merge_forward_3_levels_and_rich_datatypes() -> None:
    record_xml = """<recordinfo><title>Outer Thread</title><datalist>
      <dataitem datatype="1">
        <sourcename>Alice</sourcename><sourcetime>2026-12-26 10:00</sourcetime>
        <datadesc>Here are the nested notes</datadesc>
        <refermsgitem><displayname>Bob</displayname><content>Please forward</content></refermsgitem>
      </dataitem>
      <dataitem datatype="2">
        <sourcename>Alice</sourcename><sourcetime>2026-12-26 10:01</sourcetime><datafmt>jpg</datafmt>
      </dataitem>
      <dataitem datatype="8">
        <sourcename>Bob</sourcename><sourcetime>2026-12-26 10:02</sourcetime>
        <datatitle>summary.pdf</datatitle><datasize>2048</datasize>
      </dataitem>
      <dataitem datatype="5">
        <sourcename>Bob</sourcename><sourcetime>2026-12-26 10:03</sourcetime>
        <datatitle>Docs</datatitle><weburlitem><link>https://example.com/docs</link></weburlitem>
      </dataitem>
      <dataitem datatype="6">
        <sourcename>Bob</sourcename><sourcetime>2026-12-26 10:04</sourcetime>
        <locitem><poiname>Main Hall</poiname><label>Building A</label></locitem>
      </dataitem>
      <dataitem datatype="19">
        <sourcename>Bob</sourcename><sourcetime>2026-12-26 10:05</sourcetime>
        <datatitle>Ticket</datatitle><appbranditem><sourcedisplayname>RailApp</sourcedisplayname></appbranditem>
      </dataitem>
      <dataitem datatype="17">
        <sourcename>Carol</sourcename><sourcetime>2026-12-26 10:06</sourcetime>
        <datatitle>Level 2 Chat</datatitle>
        <recordxml><recordinfo><title>Level 2 Chat</title><datalist>
          <dataitem datatype="1">
            <sourcename>Dave</sourcename><sourcetime>2026-12-26 09:00</sourcetime>
            <datadesc>Second level message</datadesc>
          </dataitem>
          <dataitem datatype="17">
            <sourcename>Eve</sourcename><sourcetime>2026-12-26 09:05</sourcetime>
            <datatitle>Level 3 Chat</datatitle>
            <recordxml><recordinfo><title>Level 3 Chat</title><datalist>
              <dataitem datatype="1">
                <sourcename>Frank</sourcename><sourcetime>2026-12-26 08:30</sourcetime>
                <datadesc>Deepest third level message</datadesc>
              </dataitem>
              <dataitem datatype="37">
                <sourcename>Frank</sourcename><sourcetime>2026-12-26 08:31</sourcetime>
              </dataitem>
            </datalist></recordinfo></recordxml>
          </dataitem>
        </datalist></recordinfo></recordxml>
      </dataitem>
    </datalist></recordinfo>"""

    appmsg_xml = (
        f"<msg><appmsg><type>19</type><title>Outer Thread</title>"
        f"<recorditem><![CDATA[{record_xml}]]></recorditem></appmsg></msg>"
    )
    msg = parse_message((19 << 32) | 49, appmsg_xml)
    assert msg.kind == "merge_forward"
    assert msg.extra["max_depth"] == 3
    assert msg.extra["item_count"] == 7  # Top-level items only (no flattening leak!)
    assert msg.extra["total_items"] == 11  # 7 + 2 (L2) + 2 (L3)
    assert "3层" in msg.summary

    top_items = msg.extra["items"]
    assert "[引用 Bob: Please forward]" in top_items[0]["content"]
    assert top_items[1]["content"] == "[图片.jpg]"
    assert top_items[2]["content"] == "[文件] summary.pdf (2.0 KB)"
    assert "https://example.com/docs" in top_items[3]["content"]
    assert "Main Hall - Building A" in top_items[4]["content"]
    assert top_items[5]["content"] == "[小程序:RailApp] Ticket"

    l2_node = top_items[6]
    assert l2_node["kind"] == "merge_forward"
    assert l2_node["depth"] == 1
    assert len(l2_node["items"]) == 2
    assert l2_node["items"][0]["depth"] == 2
    assert l2_node["items"][0]["content"] == "Second level message"

    l3_node = l2_node["items"][1]
    assert l3_node["depth"] == 2
    assert len(l3_node["items"]) == 2
    assert l3_node["items"][0]["depth"] == 3
    assert l3_node["items"][0]["sender"] == "Frank"
    assert l3_node["items"][0]["content"] == "Deepest third level message"
    assert l3_node["items"][1]["content"] == "[表情]"


def test_recursive_merge_forward_respects_max_depth() -> None:
    # Build a 7-level deep nested merge-forward to verify MAX_RECORD_DEPTH=5 guard
    inner = (
        "<recordinfo><title>Leaf</title><datalist>"
        "<dataitem datatype='1'><sourcename>LeafUser</sourcename>"
        "<sourcetime>10:00</sourcetime><datadesc>Too deep</datadesc></dataitem>"
        "</datalist></recordinfo>"
    )
    for lvl in range(7, 0, -1):
        inner = (
            f"<recordinfo><title>L{lvl}</title><datalist>"
            f"<dataitem datatype='17'><sourcename>U{lvl}</sourcename>"
            f"<sourcetime>10:0{lvl}</sourcetime><datatitle>L{lvl}</datatitle>"
            f"<recordxml>{inner}</recordxml></dataitem>"
            f"</datalist></recordinfo>"
        )

    appmsg_xml = f"<msg><appmsg><type>19</type><title>Deep</title><recorditem><![CDATA[{inner}]]></recorditem></appmsg></msg>"
    msg = parse_message((19 << 32) | 49, appmsg_xml)
    assert msg.extra["max_depth"] == MAX_RECORD_DEPTH

    # Walk down to depth == MAX_RECORD_DEPTH and confirm truncation flag
    cur = msg.extra["items"][0]
    for _ in range(MAX_RECORD_DEPTH - 1):
        cur = cur["items"][0]
    assert cur["depth"] == MAX_RECORD_DEPTH
    assert cur["truncated_depth"] is True
    assert cur["items"] == []


def test_cli_solitaires_xml_and_nested_merge_forward_rendering(
    capsys, synthetic_db_dir: Path, privacy_config_file: Path
) -> None:
    # Inject a realistic <solitaire> XML row into solitaire.db
    stbl = f"Solitaire_{md5_hex('room_study_001@chatroom')}"
    sol_xml = (
        "<solitaire><sid>sid_cli_01</sid><au>user_alice</au><s>.</s><content><s>2</s>"
        "<i><u>user_alice</u><c>Bring laptop</c><r>1</r><t>1735200460</t></i>"
        "<i><u>user_bob</u><c>Bring adapter</c><r>2</r><t>1735200470</t></i>"
        "</content></solitaire>"
    )
    with sqlite3.connect(synthetic_db_dir / "solitaire" / "solitaire.db") as conn:
        conn.execute(
            f"INSERT INTO {stbl} VALUES ('#接龙\nLab Prep\nRoom 301', 'Thanks', "
            f"'#接龙\nLab Prep\n1. Bring laptop\n2. Bring adapter', ?, 1735200490)",
            (sol_xml,),
        )

    # JSON output must contain structured items with resolved participant names and ZERO raw XML
    code, out_json = _run_cli(
        capsys, ["solitaires", "--config", str(privacy_config_file), "--json"]
    )
    assert code == 0
    data = json.loads(out_json)
    newest = data["solitaires"][0]
    assert newest["sid"] == "sid_cli_01"
    assert newest["title"] == "Lab Prep"
    assert newest["desc"] == "Room 301"
    assert newest["creator_name"] == "Alice Remark"
    assert newest["item_count"] == 2
    assert newest["items"][0]["participant_name"] == "Alice Remark"
    assert newest["items"][1]["participant_name"] == "Bob"
    assert "<solitaire>" not in out_json

    # Human output must be readable and XML-free
    code, out_human = _run_cli(capsys, ["solitaires", "--config", str(privacy_config_file)])
    assert code == 0
    assert "Lab Prep (2条)" in out_human
    assert "1. Bring laptop (Alice Remark)" in out_human
    assert "<solitaire>" not in out_human

    # Inject a 2-level nested merge-forward message into user_alice and check messages & unread human rendering
    nested_rec = (
        "<recordinfo><title>Outer</title><datalist>"
        "<dataitem datatype='17'><sourcename>Alice</sourcename><sourcetime>11:00</sourcetime>"
        "<datatitle>Inner</datatitle><recordxml><recordinfo><title>Inner</title><datalist>"
        "<dataitem datatype='1'><sourcename>Bob</sourcename><sourcetime>10:50</sourcetime>"
        "<datadesc>Nested payload text</datadesc></dataitem>"
        "</datalist></recordinfo></recordxml></dataitem></datalist></recordinfo>"
    )
    msg_xml = f"<msg><appmsg><type>19</type><title>Outer</title><recorditem><![CDATA[{nested_rec}]]></recorditem></appmsg></msg>"
    t_alice = f"Msg_{md5_hex('user_alice')}"
    with sqlite3.connect(synthetic_db_dir / "message" / "message_0.db") as conn:
        conn.execute(
            f"INSERT INTO {t_alice} VALUES (99, 9999, ?, 99, 1, 1735200999, 0, 0, 0, 0, 0, '', ?, '', NULL, 0, 0)",
            ((19 << 32) | 49, msg_xml),
        )

    code, msg_human = _run_cli(
        capsys, ["messages", "user_alice", "--limit", "5", "--config", str(privacy_config_file)]
    )
    assert code == 0
    assert "Nested payload text" in msg_human

    code, unread_human = _run_cli(
        capsys, ["unread", "--messages-per-chat", "3", "--config", str(privacy_config_file)]
    )
    assert code == 0
    assert "Nested payload text" in unread_human
