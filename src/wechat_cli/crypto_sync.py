"""Independent MIT SQLCipher 4 incremental decryptor, key verifier, and V4 .dat image decoder.

Reads encrypted WeChat 4.x SQLite databases and WAL logs strictly read-only via APFS
copy-on-write snapshots (``clonefile`` on macOS, falling back to ``shutil.copy2``),
never mutating or locking the original WeChat storage directory.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import hmac
import json
import os
import shutil
import stat
import struct
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SQLITE_HEADER = b"SQLite format 3\x00"
PAGE_SIZE = 4096
SALT_SIZE = 16
IV_SIZE = 16
HMAC_SIZE = 64
RESERVE_SIZE = IV_SIZE + HMAC_SIZE  # 80 bytes for SQLCipher 4 (AES-256-CBC + HMAC-SHA512)
HMAC_KEY_ITER = 2

WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24
WAL_MAGIC_LE = 0x377F0682
WAL_MAGIC_BE = 0x377F0683

V4_DAT_MAGIC = b"\x07\x08V2\x08\x07"  # 070856320807
V4_DAT_HEADER_SIZE = 15

SYNC_STATE_SUFFIX = ".wechat-cli.syncstate.json"


class SyncError(RuntimeError):
    """Raised when key verification, DB decryption, or image decryption fails."""


@dataclass(frozen=True)
class KeyBundle:
    """Loaded key set from keys.json (never serialized to logs or stdout)."""

    db_keys: dict[str, bytes]
    image_aes_key: bytes | None
    image_xor_key: int | None
    source_path: Path


def _derive_mac_key(enc_key: bytes, salt: bytes) -> bytes:
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, HMAC_KEY_ITER, dklen=32)


def decrypt_sqlcipher4_page(
    page_no: int,
    raw_page: bytes,
    enc_key: bytes,
    mac_key: bytes,
    page_size: int = PAGE_SIZE,
    reserve: int = RESERVE_SIZE,
    verify_hmac: bool = True,
) -> bytes:
    """Decrypt a single SQLCipher 4 page (1-indexed) into a valid plaintext SQLite page."""
    if len(raw_page) != page_size:
        raise SyncError(f"Page {page_no} size mismatch: expected {page_size}, got {len(raw_page)}")

    start = SALT_SIZE if page_no == 1 else 0
    enc_end = page_size - reserve
    iv = raw_page[enc_end : enc_end + IV_SIZE]
    stored_mac = raw_page[enc_end + IV_SIZE : enc_end + IV_SIZE + HMAC_SIZE]
    enc_body = raw_page[start:enc_end]

    if verify_hmac:
        calc_mac = hmac.new(
            mac_key,
            enc_body + iv + struct.pack("<I", page_no),
            hashlib.sha512,
        ).digest()
        if not hmac.compare_digest(calc_mac, stored_mac):
            raise SyncError(f"HMAC verification failed on page {page_no}")

    decryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).decryptor()
    plain_body = decryptor.update(enc_body) + decryptor.finalize()
    pad = b"\x00" * reserve

    if page_no == 1:
        page_bytes = bytearray(SQLITE_HEADER + plain_body + pad)
        # Ensure decrypted file opens cleanly as standalone rollback-journal DB (no WAL required)
        if page_bytes[18] == 2:
            page_bytes[18] = 1
        if page_bytes[19] == 2:
            page_bytes[19] = 1
        # Keep SQLite header reserve byte consistent with trailing zeroed reserve bytes
        page_bytes[20] = reserve
        return bytes(page_bytes)

    return plain_body + pad


def _wal_checksum(data: bytes, s0: int, s1: int, big_endian: bool) -> tuple[int, int]:
    """Compute SQLite WAL rolling checksum over 8-byte aligned data."""
    fmt = ">2I" if big_endian else "<2I"
    mask = 0xFFFFFFFF
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & mask
        s1 = (s1 + x1 + s0) & mask
    return s0, s1


def parse_committed_wal_frames(
    wal_bytes: bytes,
    page_size: int = PAGE_SIZE,
) -> tuple[dict[int, bytes], int, int]:
    """Extract all valid committed frames from a SQLite WAL byte stream.

    Returns ``(committed_pages, final_db_pages, total_committed_frames)`` where:
      - ``committed_pages`` maps 1-based ``page_no`` -> raw encrypted page bytes (latest committed win)
      - ``final_db_pages`` is the database size in pages at the last valid commit (0 if none)
      - ``total_committed_frames`` is the count of valid committed WAL frames parsed
    """
    if len(wal_bytes) < WAL_HEADER_SIZE:
        return {}, 0, 0

    magic, _fmt_ver, wal_ps, _ckpt, salt1, salt2, hdr_ck0, hdr_ck1 = struct.unpack_from(
        ">8I", wal_bytes, 0
    )
    if magic == WAL_MAGIC_LE:
        big_endian = False
    elif magic == WAL_MAGIC_BE:
        big_endian = True
    else:
        return {}, 0, 0

    if wal_ps != page_size:
        return {}, 0, 0

    c0, c1 = _wal_checksum(wal_bytes[:24], 0, 0, big_endian)
    if c0 != hdr_ck0 or c1 != hdr_ck1:
        return {}, 0, 0

    frame_stride = WAL_FRAME_HEADER_SIZE + page_size
    pos = WAL_HEADER_SIZE
    end = len(wal_bytes)

    committed: dict[int, bytes] = {}
    pending: dict[int, bytes] = {}
    final_db_pages = 0
    committed_frame_count = 0
    frame_idx = 0

    while pos + frame_stride <= end:
        pgno, db_size_after, fs1, fs2, fck0, fck1 = struct.unpack_from(">6I", wal_bytes, pos)
        if fs1 != salt1 or fs2 != salt2 or pgno == 0:
            break
        frame_page = wal_bytes[pos + WAL_FRAME_HEADER_SIZE : pos + frame_stride]
        c0, c1 = _wal_checksum(wal_bytes[pos : pos + 8], c0, c1, big_endian)
        c0, c1 = _wal_checksum(frame_page, c0, c1, big_endian)
        if c0 != fck0 or c1 != fck1:
            break

        frame_idx += 1
        pending[pgno] = frame_page
        if db_size_after > 0:
            committed.update(pending)
            pending.clear()
            final_db_pages = db_size_after
            committed_frame_count = frame_idx

        pos += frame_stride

    return committed, final_db_pages, committed_frame_count


def cow_snapshot(src: Path, dst: Path) -> None:
    """Create a read-only snapshot using macOS APFS clonefile (CoW), falling back to copy2."""
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            clonefile = libc.clonefile
            clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
            clonefile.restype = ctypes.c_int
            if dst.exists():
                dst.unlink()
            rc = clonefile(os.fsencode(src), os.fsencode(dst), 0)
            if rc == 0:
                return
        except OSError:
            pass
    shutil.copy2(src, dst)


def load_keys_file(keys_path: Path) -> KeyBundle:
    """Load DB encryption keys and optional image AES/XOR keys from keys.json."""
    if not keys_path.is_file():
        raise SyncError(f"Keys file not found: {keys_path}")
    try:
        raw = json.loads(keys_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"Failed to read keys file {keys_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise SyncError("keys.json root must be a JSON object")

    db_keys: dict[str, bytes] = {}
    for rel_key, value in raw.items():
        if rel_key.startswith("_"):
            continue
        hex_str: str | None = None
        if isinstance(value, dict) and isinstance(value.get("enc_key"), str):
            hex_str = value["enc_key"].strip()
        elif isinstance(value, str):
            hex_str = value.strip()
        if not hex_str:
            continue
        try:
            key_bytes = bytes.fromhex(hex_str)
        except ValueError as exc:
            raise SyncError(f"Invalid hex enc_key for {rel_key}") from exc
        if len(key_bytes) != 32:
            raise SyncError(f"Expected 32-byte key for {rel_key}, got {len(key_bytes)} bytes")
        db_keys[rel_key] = key_bytes

    img_aes_raw = raw.get("_image_aes_key")
    image_aes_key: bytes | None = None
    if isinstance(img_aes_raw, str) and img_aes_raw:
        if len(img_aes_raw) == 16:
            image_aes_key = img_aes_raw.encode("ascii")
        elif len(img_aes_raw) == 32:
            try:
                image_aes_key = bytes.fromhex(img_aes_raw)
            except ValueError:
                image_aes_key = img_aes_raw.encode("ascii")[:16]
        else:
            image_aes_key = img_aes_raw.encode("utf-8")[:16]

    img_xor_raw = raw.get("_image_xor_key")
    image_xor_key: int | None = None
    if isinstance(img_xor_raw, int):
        image_xor_key = img_xor_raw & 0xFF
    elif isinstance(img_xor_raw, str) and img_xor_raw.strip():
        image_xor_key = int(img_xor_raw.strip(), 0) & 0xFF

    return KeyBundle(
        db_keys=db_keys,
        image_aes_key=image_aes_key,
        image_xor_key=image_xor_key,
        source_path=keys_path,
    )


def import_keys_file(source: Path, destination: Path, overwrite: bool = False) -> dict[str, Any]:
    """Validate and copy a keys.json file into destination with strict 0600 permissions."""
    bundle = load_keys_file(source)
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Destination keys file already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = source.read_bytes()
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw_bytes)
    finally:
        os.close(fd)
    os.chmod(destination, 0o600)
    return {
        "imported_to": str(destination),
        "db_keys_count": len(bundle.db_keys),
        "has_image_aes_key": bundle.image_aes_key is not None,
        "has_image_xor_key": bundle.image_xor_key is not None,
        "mode": f"0o{stat.S_IMODE(destination.stat().st_mode):03o}",
    }


def verify_keys(keys_path: Path, source_db_dir: Path | None) -> dict[str, Any]:
    """Verify Page 1 HMAC + SQLite header decryption for every DB listed in keys.json."""
    bundle = load_keys_file(keys_path)
    results: list[dict[str, Any]] = []
    verified_ok = 0
    missing_src = 0
    failed = 0

    for rel_path, enc_key in sorted(bundle.db_keys.items()):
        src_file = (source_db_dir / rel_path) if source_db_dir else None
        if src_file is None or not src_file.is_file():
            missing_src += 1
            results.append({"db": rel_path, "status": "missing_source", "ok": False})
            continue
        try:
            with src_file.open("rb") as fh:
                page1 = fh.read(PAGE_SIZE)
            if len(page1) < PAGE_SIZE:
                raise SyncError("Source DB smaller than one page")
            salt = page1[:SALT_SIZE]
            mac_key = _derive_mac_key(enc_key, salt)
            plain1 = decrypt_sqlcipher4_page(1, page1, enc_key, mac_key, verify_hmac=True)
            ps_val = struct.unpack_from(">H", plain1, 16)[0]
            if ps_val not in (PAGE_SIZE, 1):
                raise SyncError(f"Unexpected decrypted page_size header: {ps_val}")
            verified_ok += 1
            results.append({"db": rel_path, "status": "ok", "ok": True})
        except (OSError, SyncError) as exc:
            failed += 1
            results.append({"db": rel_path, "status": "failed", "ok": False, "error": str(exc)})

    return {
        "ok": failed == 0 and verified_ok > 0,
        "keys_path": str(keys_path),
        "source_db_dir_exists": bool(source_db_dir and source_db_dir.is_dir()),
        "total_keys": len(bundle.db_keys),
        "verified_ok": verified_ok,
        "missing_source": missing_src,
        "failed": failed,
        "has_image_aes_key": bundle.image_aes_key is not None,
        "has_image_xor_key": bundle.image_xor_key is not None,
        "databases": results,
    }


def _load_sync_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {}
    try:
        parsed = json.loads(state_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_sync_state(state_path: Path, state: dict[str, Any]) -> None:
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, state_path)


def _sync_single_db(
    rel_path: str,
    src_db: Path,
    dst_db: Path,
    enc_key: bytes,
    force: bool = False,
) -> dict[str, Any]:
    """Incrementally decrypt one encrypted SQLite DB + its WAL into dst_db atomically."""
    t0 = time.perf_counter()
    src_wal = Path(f"{src_db}-wal")
    state_path = Path(f"{dst_db}{SYNC_STATE_SUFFIX}")

    src_st = src_db.stat()
    wal_exists = src_wal.is_file()
    wal_st = src_wal.stat() if wal_exists else None
    wal_size = wal_st.st_size if wal_st else 0
    wal_mtime_ns = wal_st.st_mtime_ns if wal_st else 0

    prev = {} if force else _load_sync_state(state_path)
    dst_ready = dst_db.is_file() and dst_db.stat().st_size >= PAGE_SIZE

    if (
        dst_ready
        and prev.get("src_mtime_ns") == src_st.st_mtime_ns
        and prev.get("src_size") == src_st.st_size
        and prev.get("wal_mtime_ns") == wal_mtime_ns
        and prev.get("wal_size") == wal_size
    ):
        return {
            "db": rel_path,
            "mode": "skipped",
            "pages_decrypted": 0,
            "wal_frames": 0,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }

    dst_db.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wechat-cli-sync-", dir=str(dst_db.parent)) as tmp_str:
        tmp_dir = Path(tmp_str)
        snap_db = tmp_dir / "src.db"
        snap_wal = tmp_dir / "src.db-wal"

        # Fast-path check: main DB unchanged & only WAL changed while dst_db exists with matching salt
        can_wal_only = (
            dst_ready
            and not force
            and prev.get("src_mtime_ns") == src_st.st_mtime_ns
            and prev.get("src_size") == src_st.st_size
            and isinstance(prev.get("page1_salt_hex"), str)
            and len(prev["page1_salt_hex"]) == 32
        )

        # Snapshot WAL first if present (or both for full sync)
        if not can_wal_only:
            cow_snapshot(src_db, snap_db)
        if wal_exists and wal_size >= WAL_HEADER_SIZE:
            cow_snapshot(src_wal, snap_wal)

        wal_frames: dict[int, bytes] = {}
        wal_db_pages = 0
        wal_committed_count = 0
        if snap_wal.is_file():
            wal_frames, wal_db_pages, wal_committed_count = parse_committed_wal_frames(
                snap_wal.read_bytes(), PAGE_SIZE
            )

        out_tmp = tmp_dir / "out.db"
        pages_decrypted = 0

        if can_wal_only:
            salt = bytes.fromhex(prev["page1_salt_hex"])
            mac_key = _derive_mac_key(enc_key, salt)
            # If WAL was truncated/reset after checkpoint, fall back to full sync to avoid stale pages
            prev_wal_frames = int(prev.get("wal_committed_frames", 0))
            if wal_committed_count < prev_wal_frames:
                can_wal_only = False
                cow_snapshot(src_db, snap_db)
            else:
                cow_snapshot(dst_db, out_tmp)
                if wal_frames:
                    with out_tmp.open("r+b") as out_fh:
                        for pgno, enc_page in sorted(wal_frames.items()):
                            plain = decrypt_sqlcipher4_page(pgno, enc_page, enc_key, mac_key)
                            out_fh.seek((pgno - 1) * PAGE_SIZE)
                            out_fh.write(plain)
                            pages_decrypted += 1
                        if wal_db_pages > 0:
                            out_fh.truncate(wal_db_pages * PAGE_SIZE)
                mode_label = "wal_incremental"

        if not can_wal_only:
            src_size = snap_db.stat().st_size
            if src_size < PAGE_SIZE or src_size % PAGE_SIZE != 0:
                raise SyncError(f"Unexpected encrypted DB size for {rel_path}: {src_size}")
            total_pages = src_size // PAGE_SIZE
            with snap_db.open("rb") as in_fh:
                page1_raw = in_fh.read(PAGE_SIZE)
                salt = page1_raw[:SALT_SIZE]
                mac_key = _derive_mac_key(enc_key, salt)

                final_pages = max(total_pages, wal_db_pages)
                with out_tmp.open("wb") as out_fh:
                    # Page 1
                    p1_src = wal_frames.get(1, page1_raw)
                    out_fh.write(decrypt_sqlcipher4_page(1, p1_src, enc_key, mac_key))
                    pages_decrypted += 1

                    # Pages 2..total_pages
                    for pgno in range(2, total_pages + 1):
                        raw_p = in_fh.read(PAGE_SIZE)
                        enc_p = wal_frames.get(pgno, raw_p)
                        out_fh.write(decrypt_sqlcipher4_page(pgno, enc_p, enc_key, mac_key))
                        pages_decrypted += 1

                    # Pages appended purely in WAL beyond main DB file
                    for pgno in range(total_pages + 1, final_pages + 1):
                        enc_p = wal_frames.get(pgno)
                        if enc_p is not None:
                            out_fh.write(decrypt_sqlcipher4_page(pgno, enc_p, enc_key, mac_key))
                            pages_decrypted += 1
                        else:
                            out_fh.write(b"\x00" * PAGE_SIZE)

                    if wal_db_pages > 0 and wal_db_pages < total_pages:
                        out_fh.truncate(wal_db_pages * PAGE_SIZE)
            mode_label = "full_cow"

        os.chmod(out_tmp, 0o600)
        os.replace(out_tmp, dst_db)
        # Clean stale WAL/SHM beside decrypted target if any
        for suffix in ("-wal", "-shm"):
            stale = Path(f"{dst_db}{suffix}")
            if stale.is_file():
                with contextlib.suppress(OSError):
                    stale.unlink()

    _write_sync_state(
        state_path,
        {
            "src_mtime_ns": src_st.st_mtime_ns,
            "src_size": src_st.st_size,
            "wal_mtime_ns": wal_mtime_ns,
            "wal_size": wal_size,
            "page1_salt_hex": salt.hex(),
            "wal_committed_frames": wal_committed_count,
            "synced_at": int(time.time()),
        },
    )
    return {
        "db": rel_path,
        "mode": mode_label,
        "pages_decrypted": pages_decrypted,
        "wal_frames": wal_committed_count,
        "ms": round((time.perf_counter() - t0) * 1000, 1),
    }


def sync_databases(
    keys_path: Path,
    source_db_dir: Path,
    target_db_dir: Path,
    only_dbs: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Incrementally decrypt changed WeChat 4.x SQLite databases into target_db_dir."""
    if not source_db_dir.is_dir():
        raise SyncError(f"Encrypted WeChat db_storage directory not found: {source_db_dir}")

    t_start = time.perf_counter()
    bundle = load_keys_file(keys_path)
    target_db_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(target_db_dir, 0o700)

    filters = [f.strip().lower() for f in (only_dbs or []) if f.strip()]
    results: list[dict[str, Any]] = []
    synced_count = 0
    skipped_count = 0
    error_count = 0

    for rel_path, enc_key in sorted(bundle.db_keys.items()):
        if filters and not any(f in rel_path.lower() for f in filters):
            continue
        src_db = source_db_dir / rel_path
        if not src_db.is_file():
            continue
        dst_db = target_db_dir / rel_path
        try:
            item = _sync_single_db(rel_path, src_db, dst_db, enc_key, force=force)
            results.append(item)
            if item["mode"] == "skipped":
                skipped_count += 1
            else:
                synced_count += 1
        except (OSError, SyncError) as exc:
            error_count += 1
            results.append({"db": rel_path, "mode": "error", "error": str(exc)})

    return {
        "ok": error_count == 0,
        "target_db_dir": str(target_db_dir),
        "total_considered": len(results),
        "synced": synced_count,
        "skipped": skipped_count,
        "errors": error_count,
        "total_ms": round((time.perf_counter() - t_start) * 1000, 1),
        "databases": results,
    }


def detect_image_extension(data: bytes) -> str:
    """Detect image file extension from decrypted magic bytes."""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"\x89PNG":
        return ".png"
    if data[:4] == b"GIF8":
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"wxgf":
        return ".wxgf"
    if data[:2] == b"BM":
        return ".bmp"
    return ".bin"


def decrypt_wechat_dat(
    raw: bytes,
    aes_key: bytes | None = None,
    xor_key: int | None = None,
) -> tuple[bytes, str, str]:
    """Decrypt a WeChat image .dat payload (V4 AES+XOR, legacy single-byte XOR, or plaintext).

    Returns ``(plaintext_bytes, extension, cipher_format)``.
    """
    if not raw:
        raise SyncError("Empty image payload")

    # Already plaintext image?
    plain_ext = detect_image_extension(raw)
    if plain_ext != ".bin":
        return raw, plain_ext, "plaintext"

    # WeChat 4.x V2 .dat format:
    # [0:6]   magic = 07 08 56 32 08 07 ("\x07\x08V2\x08\x07")
    # [6:10]  uint32 LE aes_plain_len (PKCS7-padded AES-128-ECB ciphertext follows header)
    # [10:14] uint32 LE xor_tail_len
    # [14]    1-byte flags/version
    if len(raw) >= V4_DAT_HEADER_SIZE and raw[:6] == V4_DAT_MAGIC:
        if aes_key is None:
            raise SyncError(
                "V4 .dat image requires _image_aes_key in keys.json. "
                "Run `wechat-cli keys verify` to check key availability."
            )
        aes_len, xor_len = struct.unpack_from("<II", raw, 6)
        aes_ct_len = ((aes_len // 16) + 1) * 16 if aes_len > 0 else 0
        if V4_DAT_HEADER_SIZE + aes_ct_len + xor_len > len(raw):
            raise SyncError(
                f"Malformed V4 .dat header: size={len(raw)}, aes_ct={aes_ct_len}, xor={xor_len}"
            )

        plain_head = b""
        if aes_ct_len > 0:
            dec = Cipher(algorithms.AES(aes_key), modes.ECB()).decryptor()
            padded = dec.update(raw[V4_DAT_HEADER_SIZE : V4_DAT_HEADER_SIZE + aes_ct_len]) + dec.finalize()
            pad = padded[-1]
            if 1 <= pad <= 16 and padded[-pad:] == bytes([pad]) * pad:
                plain_head = padded[:-pad]
            else:
                plain_head = padded[:aes_len]

        mid_start = V4_DAT_HEADER_SIZE + aes_ct_len
        mid_end = len(raw) - xor_len if xor_len > 0 else len(raw)
        plain_mid = raw[mid_start:mid_end]

        plain_tail = b""
        if xor_len > 0:
            if xor_key is None:
                raise SyncError("V4 .dat image requires _image_xor_key in keys.json")
            xk = xor_key & 0xFF
            plain_tail = bytes(b ^ xk for b in raw[mid_end:])

        out = plain_head + plain_mid + plain_tail
        return out, detect_image_extension(out), "v4_aes_xor"

    # Legacy single-byte XOR .dat (auto-detect XOR byte from known image magic pairs)
    if len(raw) >= 4:
        known_headers = (
            (b"\xff\xd8\xff", ".jpg"),
            (b"\x89\x50\x4e", ".png"),
            (b"GIF", ".gif"),
            (b"RIF", ".webp"),
        )
        for magic, ext in known_headers:
            cand = raw[0] ^ magic[0]
            if (raw[1] ^ cand) == magic[1] and (raw[2] ^ cand) == magic[2]:
                out = bytes(b ^ cand for b in raw)
                return out, detect_image_extension(out) or ext, "legacy_xor"

    raise SyncError("Unrecognized .dat image encryption format")
