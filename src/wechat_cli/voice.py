"""Voice payload detection, OPUS/SILK decoding, and offline whisper.cpp transcription."""

from __future__ import annotations

import ctypes
import ctypes.util
import io
import os
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

OPUS_RAW_V1_MAGIC = b"#!OPUS_RAW_V1"
SILK_V3_MAGIC = b"#!SILK_V3"
WECHAT_SILK_MAGIC = b"\x02#!SILK_V3"
OGG_MAGIC = b"OggS"

LIBOPUS_CANDIDATES = (
    "/opt/homebrew/lib/libopus.0.dylib",
    "/opt/homebrew/lib/libopus.dylib",
    "/usr/local/lib/libopus.0.dylib",
    "/usr/local/lib/libopus.dylib",
    "libopus.so.0",
    "libopus.so",
)


class VoiceDecodeError(RuntimeError):
    """Raised when a voice blob cannot be decoded or transcribed."""


def detect_voice_format(data: bytes) -> str:
    """Detect WeChat voice blob container/codec format from header magic bytes."""
    if not data:
        return "empty"
    if data.startswith(OPUS_RAW_V1_MAGIC):
        return "opus_raw_v1"
    if data.startswith(WECHAT_SILK_MAGIC) or data.startswith(SILK_V3_MAGIC):
        return "silk_v3"
    if data.startswith(OGG_MAGIC):
        return "ogg_opus"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data.startswith(b"#!AMR"):
        return "amr"
    return "unknown"


def parse_opus_raw_v1(data: bytes) -> list[bytes]:
    """Extract raw Opus packets from WeChat 4.x ``#!OPUS_RAW_V1`` framed audio.

    Binary layout:
      - bytes 0..12: ASCII magic ``#!OPUS_RAW_V1`` (13 bytes)
      - bytes 13..15: 3-byte header (observed ``[0x02, 0x01, 0x00]``)
      - bytes 16..EOF: repeated ``[uint16_le packet_len][opus_packet_bytes]``
    """
    if not data.startswith(OPUS_RAW_V1_MAGIC):
        raise VoiceDecodeError("Data does not start with #!OPUS_RAW_V1 header")
    if len(data) < len(OPUS_RAW_V1_MAGIC) + 3:
        raise VoiceDecodeError("Truncated #!OPUS_RAW_V1 header")

    pos = len(OPUS_RAW_V1_MAGIC) + 3
    end = len(data)
    packets: list[bytes] = []
    while pos + 2 <= end:
        pkt_len = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if pkt_len == 0:
            break
        if pos + pkt_len > end:
            raise VoiceDecodeError(
                f"Truncated OPUS_RAW_V1 packet at offset {pos}: need {pkt_len} bytes, {end - pos} left"
            )
        packets.append(data[pos : pos + pkt_len])
        pos += pkt_len

    if not packets:
        raise VoiceDecodeError("No Opus packets found in #!OPUS_RAW_V1 stream")
    return packets


def parse_ogg_opus_packets(data: bytes) -> list[bytes]:
    """Extract Opus audio packets from an Ogg Opus container (skipping OpusHead/OpusTags)."""
    if not data.startswith(OGG_MAGIC):
        raise VoiceDecodeError("Data does not start with OggS magic")

    pos = 0
    end = len(data)
    packets: list[bytes] = []
    current = bytearray()

    while pos + 27 <= end:
        if data[pos : pos + 4] != OGG_MAGIC:
            break
        page_segments = data[pos + 26]
        seg_table_start = pos + 27
        seg_table_end = seg_table_start + page_segments
        if seg_table_end > end:
            break
        lacing = data[seg_table_start:seg_table_end]
        body_pos = seg_table_end
        for seg_len in lacing:
            if body_pos + seg_len > end:
                body_pos = end
                break
            current.extend(data[body_pos : body_pos + seg_len])
            body_pos += seg_len
            if seg_len < 255:
                pkt = bytes(current)
                current.clear()
                if pkt and not pkt.startswith(b"OpusHead") and not pkt.startswith(b"OpusTags"):
                    packets.append(pkt)
        pos = body_pos

    if current:
        pkt = bytes(current)
        if not pkt.startswith(b"OpusHead") and not pkt.startswith(b"OpusTags"):
            packets.append(pkt)

    if not packets:
        raise VoiceDecodeError("No Opus audio packets found in Ogg container")
    return packets


def find_libopus() -> str | None:
    """Locate the shared libopus library on macOS or Linux."""
    env_lib = os.environ.get("WECHAT_CLI_LIBOPUS")
    if env_lib and Path(env_lib).is_file():
        return env_lib
    for candidate in LIBOPUS_CANDIDATES:
        if candidate.startswith("/") and Path(candidate).is_file():
            return candidate
    found = ctypes.util.find_library("opus")
    if found:
        return found
    for candidate in LIBOPUS_CANDIDATES:
        if not candidate.startswith("/"):
            try:
                ctypes.CDLL(candidate)
                return candidate
            except OSError:
                continue
    return None


def has_pilk() -> bool:
    """Return True if optional ``pilk`` SILK decoder is importable."""
    try:
        import pilk  # noqa: F401
    except ImportError:
        return False
    return True


def decode_opus_packets_to_pcm(
    packets: list[bytes],
    sample_rate: int = 16000,
    channels: int = 1,
) -> bytes:
    """Decode raw Opus packets to 16-bit signed LE PCM via ctypes libopus."""
    lib_path = find_libopus()
    if not lib_path:
        raise VoiceDecodeError(
            "libopus shared library not found. Install opus (e.g. `brew install opus`) "
            "or set WECHAT_CLI_LIBOPUS."
        )

    lib = ctypes.CDLL(lib_path)
    lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decode.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int16),
        ctypes.c_int,
        ctypes.c_int,
    ]
    lib.opus_decode.restype = ctypes.c_int
    lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
    lib.opus_decoder_destroy.restype = None

    err = ctypes.c_int(0)
    decoder = lib.opus_decoder_create(sample_rate, channels, ctypes.byref(err))
    if not decoder or err.value != 0:
        raise VoiceDecodeError(f"opus_decoder_create failed with code {err.value}")

    # Maximum Opus frame duration is 120 ms (sample_rate * 120 / 1000 samples per channel)
    max_frame_size = int(sample_rate * 120 / 1000)
    out_buf = (ctypes.c_int16 * (max_frame_size * channels))()
    pcm_chunks: list[bytes] = []

    try:
        for pkt in packets:
            decoded_samples = lib.opus_decode(decoder, pkt, len(pkt), out_buf, max_frame_size, 0)
            if decoded_samples < 0:
                continue
            if decoded_samples > 0:
                byte_len = decoded_samples * channels * 2
                pcm_chunks.append(ctypes.string_at(out_buf, byte_len))
    finally:
        lib.opus_decoder_destroy(decoder)

    pcm = b"".join(pcm_chunks)
    if not pcm:
        raise VoiceDecodeError("libopus decoded zero PCM samples from Opus packets")
    return pcm


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = 16000, channels: int = 1) -> bytes:
    """Wrap 16-bit signed LE PCM samples in a standard RIFF WAVE header."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def decode_silk_to_wav(data: bytes, sample_rate: int = 16000) -> bytes:
    """Decode SILK v3 (with or without leading 0x02 WeChat byte) to WAV using optional pilk."""
    try:
        import pilk
    except ImportError as exc:
        raise VoiceDecodeError(
            "SILK v3 decoding requires optional dependency `pilk`. "
            "Install with `pip install 'wechat-cli[silk]'` or `uv add pilk`."
        ) from exc

    with tempfile.TemporaryDirectory(prefix="wechat-cli-silk-") as tmpdir:
        silk_path = Path(tmpdir) / "input.silk"
        pcm_path = Path(tmpdir) / "output.pcm"
        silk_path.write_bytes(data)
        pilk.decode(str(silk_path), str(pcm_path), pcm_rate=sample_rate)
        pcm = pcm_path.read_bytes()
    return pcm_to_wav_bytes(pcm, sample_rate=sample_rate, channels=1)


def decode_voice_to_wav(data: bytes, sample_rate: int = 16000) -> tuple[bytes, str]:
    """Decode a WeChat voice blob (OPUS_RAW_V1, Ogg Opus, SILK_V3, or WAV) into WAV bytes."""
    fmt = detect_voice_format(data)
    if fmt == "wav":
        return data, fmt
    if fmt == "opus_raw_v1":
        packets = parse_opus_raw_v1(data)
        pcm = decode_opus_packets_to_pcm(packets, sample_rate=sample_rate, channels=1)
        return pcm_to_wav_bytes(pcm, sample_rate=sample_rate, channels=1), fmt
    if fmt == "ogg_opus":
        packets = parse_ogg_opus_packets(data)
        pcm = decode_opus_packets_to_pcm(packets, sample_rate=sample_rate, channels=1)
        return pcm_to_wav_bytes(pcm, sample_rate=sample_rate, channels=1), fmt
    if fmt == "silk_v3":
        return decode_silk_to_wav(data, sample_rate=sample_rate), fmt
    raise VoiceDecodeError(f"Unsupported voice format: {fmt}")


def transcribe_wav_with_whisper(
    wav_path: Path,
    whisper_bin: Path,
    model_path: Path,
    language: str = "zh",
    timeout_sec: int = 120,
) -> str:
    """Run local whisper.cpp CLI binary against a 16kHz WAV file and return transcript text."""
    cmd = [
        str(whisper_bin),
        "-m",
        str(model_path),
        "-f",
        str(wav_path),
        "-l",
        language,
        "-nt",
        "-np",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except OSError as exc:
        raise VoiceDecodeError(f"Failed to execute {whisper_bin}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise VoiceDecodeError(f"whisper.cpp timed out after {timeout_sec}s") from exc

    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise VoiceDecodeError(f"whisper.cpp exited with {proc.returncode}: {err_msg[:300]}")

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return " ".join(lines).strip()


def transcribe_voice_blob(
    data: bytes,
    whisper_bin: Path | None,
    model_path: Path | None,
    language: str = "zh",
) -> dict[str, str]:
    """Decode voice bytes to temporary 16kHz WAV and run offline whisper.cpp transcription."""
    if not whisper_bin or not whisper_bin.is_file():
        raise VoiceDecodeError(
            "whisper-cli not found. Install whisper.cpp (e.g. `brew install whisper-cpp`) "
            "or set WECHAT_CLI_WHISPER_BIN."
        )
    if not model_path or not model_path.is_file():
        raise VoiceDecodeError(
            "Whisper ggml model not found. Download ggml-base.bin and set WECHAT_CLI_WHISPER_MODEL."
        )

    wav_bytes, fmt = decode_voice_to_wav(data, sample_rate=16000)
    with tempfile.TemporaryDirectory(prefix="wechat-cli-whisper-") as tmpdir:
        wav_path = Path(tmpdir) / "audio.wav"
        wav_path.write_bytes(wav_bytes)
        transcript = transcribe_wav_with_whisper(
            wav_path=wav_path,
            whisper_bin=whisper_bin,
            model_path=model_path,
            language=language,
        )
    return {"format": fmt, "transcript": transcript}
