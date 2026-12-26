"""Unit tests for voice container detection, OPUS_RAW_V1 / Ogg parsing, and whisper CLI wrapper."""

from __future__ import annotations

import struct
from pathlib import Path
from unittest import mock

import pytest
from conftest import make_opus_raw_v1

from wechat_cli.voice import (
    VoiceDecodeError,
    decode_voice_to_wav,
    detect_voice_format,
    parse_ogg_opus_packets,
    parse_opus_raw_v1,
    pcm_to_wav_bytes,
    transcribe_voice_blob,
)


def _make_ogg_page(packets: list[bytes]) -> bytes:
    """Build a minimal synthetic Ogg page containing small (<255B) packets."""
    lacing = bytes(len(p) for p in packets)
    header = bytearray(b"OggS")
    header.extend(bytes(22))  # version, flags, granule, serial, seq, crc
    header.append(len(lacing))
    header.extend(lacing)
    for p in packets:
        header.extend(p)
    return bytes(header)


def test_detect_voice_format() -> None:
    assert detect_voice_format(b"#!OPUS_RAW_V1\x02\x01\x00") == "opus_raw_v1"
    assert detect_voice_format(b"\x02#!SILK_V3abc") == "silk_v3"
    assert detect_voice_format(b"#!SILK_V3abc") == "silk_v3"
    assert detect_voice_format(b"OggS\x00\x02") == "ogg_opus"
    assert detect_voice_format(b"RIFF\x24\x00\x00\x00WAVEfmt ") == "wav"
    assert detect_voice_format(b"") == "empty"


def test_parse_opus_raw_v1_valid_and_truncated() -> None:
    blob = make_opus_raw_v1([b"\xb8\x11\x22", b"\xb8\x33\x44\x55"])
    packets = parse_opus_raw_v1(blob)
    assert packets == [b"\xb8\x11\x22", b"\xb8\x33\x44\x55"]

    bad = b"#!OPUS_RAW_V1\x02\x01\x00" + struct.pack("<H", 50) + b"\xb8\x00"
    with pytest.raises(VoiceDecodeError):
        parse_opus_raw_v1(bad)


def test_parse_ogg_opus_packets_skips_headers() -> None:
    page = _make_ogg_page([b"OpusHead\x01\x01", b"OpusTags\x00", b"\xb8\xaa\xbb"])
    assert parse_ogg_opus_packets(page) == [b"\xb8\xaa\xbb"]


def test_pcm_to_wav_and_transcribe_pipeline(tmp_path: Path) -> None:
    wav_bytes = pcm_to_wav_bytes(b"\x00\x00" * 320, sample_rate=16000, channels=1)
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes[8:12] == b"WAVE"

    out_wav, fmt = decode_voice_to_wav(wav_bytes)
    assert fmt == "wav"
    assert out_wav == wav_bytes

    fake_bin = tmp_path / "whisper-cli"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_model = tmp_path / "ggml-base.bin"
    fake_model.write_bytes(b"model")

    blob = make_opus_raw_v1([b"\xb8\x01\x02"])
    with (
        mock.patch("wechat_cli.voice.decode_opus_packets_to_pcm", return_value=b"\x00\x00" * 320),
        mock.patch("wechat_cli.voice.transcribe_wav_with_whisper", return_value="测试离线转写"),
    ):
        result = transcribe_voice_blob(blob, whisper_bin=fake_bin, model_path=fake_model, language="zh")
    assert result == {"format": "opus_raw_v1", "transcript": "测试离线转写"}
