"""Unit tests for WeChat 4.x message, Pay/Biz card, Moments, and protobuf parsers."""

from __future__ import annotations

import zstandard
from conftest import make_fmessage_detail, make_voice_packed_info

from wechat_cli.db import decompress_content
from wechat_cli.parsers import (
    extract_amount,
    extract_voice_cached_transcript,
    parse_biz_record,
    parse_fmessage_detail,
    parse_local_type,
    parse_message,
    parse_moment_xml,
    parse_pay_record,
)


def test_parse_local_type_and_zstd_decompress() -> None:
    assert parse_local_type((57 << 32) | 49) == (49, 57)
    assert parse_local_type((2000 << 32) | 49) == (49, 2000)
    raw = "Hello zstd 世界"
    compressed = zstandard.ZstdCompressor().compress(raw.encode("utf-8"))
    assert decompress_content(compressed, ct_flag=4) == raw
    assert decompress_content(compressed, ct_flag=None) == raw


def test_parse_rich_messages() -> None:
    # Link card
    link = parse_message(
        (5 << 32) | 49,
        "<msg><appmsg><title>Docs</title><url>https://example.com/d</url></appmsg></msg>",
    )
    assert link.kind == "link"
    assert "https://example.com/d" in link.summary

    # File with human size
    fmsg = parse_message(
        (6 << 32) | 49,
        "<msg><appmsg><title>spec.pdf</title><appattach><totallen>1536</totallen><fileext>pdf</fileext></appattach></appmsg></msg>",
    )
    assert fmsg.kind == "file"
    assert fmsg.extra["size_human"] == "1.5 KB"

    # Group message prefix extraction
    gmsg = parse_message(1, "user_bob:\nHello group", is_group=True)
    assert gmsg.sender_from_content == "user_bob"
    assert gmsg.summary == "Hello group"

    # URL in group message must NOT be split as sender prefix
    url_msg = parse_message(1, "https://example.com/path", is_group=True)
    assert url_msg.sender_from_content is None
    assert url_msg.summary == "https://example.com/path"


def test_voice_cached_transcript_both_formats() -> None:
    pb_nested = make_voice_packed_info("明天开会讨论方案", nested=True)
    assert extract_voice_cached_transcript(pb_nested) == "明天开会讨论方案"

    pb_direct = make_voice_packed_info("直接文本缓存", nested=False)
    assert extract_voice_cached_transcript(pb_direct) == "直接文本缓存"


def test_pay_and_biz_parsers() -> None:
    assert extract_amount("￥1,234.50") == (1234.5, "CNY")
    assert extract_amount("USD 19.99") == (19.99, "USD")

    xml = """<msg><appmsg><title>微信支付凭证</title><mmreader>
      <template_header><title>微信支付凭证</title><transaction_id>tx_99</transaction_id></template_header>
      <template_detail><line_content>
        <topline><key><word>使用储蓄卡支付</word></key><value><word>¥35.00</word></value></topline>
        <lines><line><key><word>商户名称</word></key><value><word>Bookstore</word></value></line></lines>
      </line_content></template_detail>
    </mmreader></appmsg></msg>"""
    rec = parse_pay_record(xml, create_time=1735200000)
    assert rec is not None
    assert rec["direction"] == "expense"
    assert rec["merchant"] == "Bookstore"
    assert rec["amount"] == 35.0

    # WeChat 4.x voucher style where merchant is in template_header/display_name
    voucher_xml = """<msg><appmsg><title>微信支付凭证</title><mmreader>
      <template_header><title>微信支付凭证</title><display_name>Metro Transit</display_name></template_header>
      <template_detail><line_content>
        <topline><key><word>使用储蓄卡支付</word></key><value><word>￥4.00</word></value></topline>
      </line_content></template_detail>
    </mmreader></appmsg></msg>"""
    vrec = parse_pay_record(voucher_xml, create_time=1735200050)
    assert vrec is not None
    assert vrec["merchant"] == "Metro Transit"
    assert vrec["amount"] == 4.0

    article_xml = """<msg><appmsg><mmreader><category>
      <item><title>Release Notes</title><url>https://example.com/rel</url><digest>Summary</digest><pub_time>1735200000</pub_time></item>
    </category></mmreader></appmsg></msg>"""
    biz = parse_biz_record(article_xml, "biz_news", "Tech News", 1735200000)
    assert biz["kind"] == "articles"
    assert biz["articles"][0]["title"] == "Release Notes"


def test_moment_and_fmessage_parsers() -> None:
    xml = """<SnsDataItem><TimelineObject>
      <createTime>1735200100</createTime>
      <contentDesc>Coffee break</contentDesc>
      <location city="Shanghai" poiName="Quiet Cafe"/>
      <ContentObject><type>1</type><mediaList><media/></mediaList></ContentObject>
    </TimelineObject></SnsDataItem>"""
    m = parse_moment_xml(xml, tid=1, username="user_alice", display_name="Alice")
    assert m["text"] == "Coffee break"
    assert m["location"]["poi_name"] == "Quiet Cafe"
    assert m["media_count"] == 1

    blob = make_fmessage_detail([("Nice to meet you", 1735200200, 0)])
    entries = parse_fmessage_detail(blob)
    assert len(entries) == 1
    assert entries[0]["text"] == "Nice to meet you"
    assert entries[0]["is_sender"] is False
