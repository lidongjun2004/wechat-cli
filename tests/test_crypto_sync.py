"""Unit tests for independent SQLCipher 4 decryptor, WAL replay, key verification, and V4 .dat images."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import stat
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from wechat_cli.crypto_sync import (
    PAGE_SIZE,
    RESERVE_SIZE,
    SALT_SIZE,
    V4_DAT_MAGIC,
    WAL_MAGIC_LE,
    SyncError,
    _derive_mac_key,
    _wal_checksum,
    decrypt_wechat_dat,
    import_keys_file,
    sync_databases,
    verify_keys,
)


def _encrypt_sqlcipher4_page(
    page_no: int,
    plain_page: bytes,
    enc_key: bytes,
    mac_key: bytes,
    salt: bytes,
    iv: bytes,
) -> bytes:
    """Encrypt a plaintext SQLite page into SQLCipher 4 format for synthetic round-trip testing."""
    assert len(plain_page) == PAGE_SIZE
    start = SALT_SIZE if page_no == 1 else 0
    enc_end = PAGE_SIZE - RESERVE_SIZE
    body = plain_page[start:enc_end]
    encryptor = Cipher(algorithms.AES(enc_key), modes.CBC(iv)).encryptor()
    enc_body = encryptor.update(body) + encryptor.finalize()
    mac = hmac.new(mac_key, enc_body + iv + struct.pack("<I", page_no), hashlib.sha512).digest()
    prefix = salt if page_no == 1 else b""
    return prefix + enc_body + iv + mac


def _make_encrypted_sqlite(
    plain_db_path: Path,
    enc_db_path: Path,
    enc_key: bytes,
    salt: bytes,
    wal_override_pages: dict[int, bytes] | None = None,
) -> None:
    raw = plain_db_path.read_bytes()
    assert len(raw) % PAGE_SIZE == 0
    mac_key = _derive_mac_key(enc_key, salt)
    total_pages = len(raw) // PAGE_SIZE
    enc_pages = []
    for pgno in range(1, total_pages + 1):
        p = raw[(pgno - 1) * PAGE_SIZE : pgno * PAGE_SIZE]
        iv = hashlib.sha256(f"iv-{pgno}".encode()).digest()[:16]
        enc_pages.append(_encrypt_sqlcipher4_page(pgno, p, enc_key, mac_key, salt, iv))
    enc_db_path.parent.mkdir(parents=True, exist_ok=True)
    enc_db_path.write_bytes(b"".join(enc_pages))

    if wal_override_pages:
        salt1, salt2 = 0x11223344, 0x55667788
        hdr_prefix = struct.pack(">6I", WAL_MAGIC_LE, 3007000, PAGE_SIZE, 0, salt1, salt2)
        c0, c1 = _wal_checksum(hdr_prefix, 0, 0, big_endian=False)
        wal = bytearray(hdr_prefix + struct.pack(">2I", c0, c1))
        items = sorted(wal_override_pages.items())
        for idx, (pgno, plain_p) in enumerate(items):
            iv = hashlib.sha256(f"wal-iv-{pgno}".encode()).digest()[:16]
            enc_p = _encrypt_sqlcipher4_page(pgno, plain_p, enc_key, mac_key, salt, iv)
            commit_sz = max(total_pages, max(wal_override_pages)) if idx == len(items) - 1 else 0
            f_prefix = struct.pack(">2I", pgno, commit_sz)
            c0, c1 = _wal_checksum(f_prefix, c0, c1, big_endian=False)
            c0, c1 = _wal_checksum(enc_p, c0, c1, big_endian=False)
            wal.extend(struct.pack(">6I", pgno, commit_sz, salt1, salt2, c0, c1))
            wal.extend(enc_p)
        Path(f"{enc_db_path}-wal").write_bytes(bytes(wal))


def encrypt_v4_dat(plain: bytes, aes_key: bytes, xor_key: int, aes_len: int = 1024) -> bytes:
    """Create a synthetic WeChat 4.x V4 .dat payload for round-trip testing."""
    head_len = min(len(plain), aes_len)
    head = plain[:head_len]
    pad_len = 16 - (len(head) % 16)
    head_padded = head + bytes([pad_len]) * pad_len
    enc = Cipher(algorithms.AES(aes_key), modes.ECB()).encryptor()
    ct_head = enc.update(head_padded) + enc.finalize()

    tail = plain[head_len:]
    xor_tail = bytes(b ^ (xor_key & 0xFF) for b in tail)
    header = V4_DAT_MAGIC + struct.pack("<II", head_len, len(xor_tail)) + b"\x01"
    return header + ct_head + xor_tail


def _init_sqlite_with_reserve(path: Path, reserve: int = RESERVE_SIZE) -> None:
    """Create an empty SQLite DB whose page header sets reserve bytes (usable_size = 4096 - reserve)."""
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("CREATE TABLE _init (x INT)")
        conn.execute("DROP TABLE _init")
        conn.execute("VACUUM")
        conn.commit()
    raw = bytearray(path.read_bytes())
    raw[20] = reserve
    struct.pack_into(">I", raw, 28, 1)  # 1 page in database
    struct.pack_into(">I", raw, 32, 0)  # no freelist trunk
    struct.pack_into(">I", raw, 36, 0)  # 0 freelist pages
    usable = PAGE_SIZE - reserve
    raw[100] = 0x0D
    struct.pack_into(">H", raw, 101, 0)
    struct.pack_into(">H", raw, 103, 0)
    struct.pack_into(">H", raw, 105, usable)
    raw[107] = 0
    raw[108:] = b"\x00" * (len(raw) - 108)
    path.write_bytes(bytes(raw[:PAGE_SIZE]))


def test_sqlcipher4_sync_and_wal_incremental_replay(tmp_path: Path) -> None:
    # Build two SQLite snapshots with authentic SQLCipher 4 page geometry (page_size=4096, reserve=80)
    plain_v1 = tmp_path / "plain_v1.db"
    _init_sqlite_with_reserve(plain_v1, RESERVE_SIZE)
    with sqlite3.connect(plain_v1) as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO notes VALUES (1, 'v1 initial row')")
        conn.commit()

    plain_v2 = tmp_path / "plain_v2.db"
    plain_v2.write_bytes(plain_v1.read_bytes())
    with sqlite3.connect(plain_v2) as conn:
        conn.execute("INSERT INTO notes VALUES (2, 'v2 wal incremental row')")
        conn.commit()

    enc_key = bytes(range(32))
    salt = bytes(range(100, 116))
    src_dir = tmp_path / "db_storage"
    dst_dir = tmp_path / "decrypted"
    enc_db = src_dir / "session" / "session.db"

    # Initial encrypted DB (v1)
    _make_encrypted_sqlite(plain_v1, enc_db, enc_key, salt)

    keys_path = tmp_path / "keys.json"
    keys_path.write_text(
        json.dumps(
            {
                "session/session.db": {"enc_key": enc_key.hex()},
                "_image_aes_key": "0123456789abcdef",
                "_image_xor_key": 0x5A,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(keys_path, 0o600)

    # 1. verify_keys passes
    v_res = verify_keys(keys_path, src_dir)
    assert v_res["ok"] is True
    assert v_res["verified_ok"] == 1
    assert v_res["has_image_aes_key"] is True

    # 2. First sync -> full_cow
    s1 = sync_databases(keys_path, src_dir, dst_dir)
    assert s1["ok"] is True
    assert s1["synced"] == 1
    assert s1["databases"][0]["mode"] == "full_cow"

    with sqlite3.connect(dst_dir / "session" / "session.db") as conn:
        rows = conn.execute("SELECT id, body FROM notes ORDER BY id").fetchall()
    assert rows == [(1, "v1 initial row")]

    # 3. Second sync with no changes -> skipped
    s2 = sync_databases(keys_path, src_dir, dst_dir)
    assert s2["skipped"] == 1
    assert s2["synced"] == 0

    # 4. Append WAL frames representing v2 changes (without changing main enc_db mtime/size!)
    orig_stat = enc_db.stat()
    v1_bytes = plain_v1.read_bytes()
    v2_bytes = plain_v2.read_bytes()
    changed_pages = {}
    for pgno in range(1, len(v2_bytes) // PAGE_SIZE + 1):
        p2 = v2_bytes[(pgno - 1) * PAGE_SIZE : pgno * PAGE_SIZE]
        p1 = v1_bytes[(pgno - 1) * PAGE_SIZE : pgno * PAGE_SIZE] if pgno * PAGE_SIZE <= len(v1_bytes) else b""
        if p2 != p1:
            changed_pages[pgno] = p2
    assert changed_pages

    _make_encrypted_sqlite(plain_v1, enc_db, enc_key, salt, wal_override_pages=changed_pages)
    # Restore exact mtime so sync triggers wal_incremental fast path
    os.utime(enc_db, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    s3 = sync_databases(keys_path, src_dir, dst_dir)
    assert s3["ok"] is True
    assert s3["synced"] == 1
    assert s3["databases"][0]["mode"] == "wal_incremental"

    with sqlite3.connect(dst_dir / "session" / "session.db") as conn:
        rows2 = conn.execute("SELECT id, body FROM notes ORDER BY id").fetchall()
    assert rows2 == [(1, "v1 initial row"), (2, "v2 wal incremental row")]


def test_import_keys_enforces_0600(tmp_path: Path) -> None:
    src = tmp_path / "src_keys.json"
    src.write_text(json.dumps({"session/session.db": {"enc_key": "aa" * 32}}), encoding="utf-8")
    dst = tmp_path / "cli_cfg" / "keys.json"
    res = import_keys_file(src, dst)
    assert res["db_keys_count"] == 1
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600


def test_v4_dat_and_legacy_xor_image_decryption() -> None:
    aes_key = b"0123456789abcdef"
    xor_key = 0x3C
    fake_jpg = b"\xff\xd8\xff\xe0" + (b"A" * 1500) + b"\xff\xd9"

    # V4 AES+XOR round-trip
    dat_v4 = encrypt_v4_dat(fake_jpg, aes_key, xor_key)
    plain, ext, cipher = decrypt_wechat_dat(dat_v4, aes_key=aes_key, xor_key=xor_key)
    assert cipher == "v4_aes_xor"
    assert ext == ".jpg"
    assert plain == fake_jpg

    # Legacy single-byte XOR auto-detection
    dat_xor = bytes(b ^ 0x77 for b in fake_jpg)
    plain2, ext2, cipher2 = decrypt_wechat_dat(dat_xor)
    assert cipher2 == "legacy_xor"
    assert ext2 == ".jpg"
    assert plain2 == fake_jpg

    # Missing key raises SyncError
    with pytest.raises(SyncError):
        decrypt_wechat_dat(dat_v4, aes_key=None, xor_key=None)
