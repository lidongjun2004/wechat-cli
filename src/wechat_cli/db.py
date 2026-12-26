"""Strict read-only SQLite access layer for decrypted WeChat 4.x databases."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import zstandard

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_SHARD_RE = re.compile(r"^(message|biz_message|media)_(\d+)\.db$")
_DCTX = zstandard.ZstdDecompressor()


def md5_hex(value: str) -> str:
    """Return lowercase MD5 hex digest used by WeChat 4.x table sharding."""
    return hashlib.md5(value.encode("utf-8")).hexdigest()


def decompress_content(value: Any, ct_flag: int | None = None) -> str:
    """Decode message_content / compress_content (handles WCDB zstd BLOBs and plain text)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if not raw:
            return ""
        if raw[:4] == ZSTD_MAGIC or ct_flag == 4:
            try:
                return _DCTX.decompress(raw).decode("utf-8", errors="replace")
            except zstandard.ZstdError:
                pass
        return raw.decode("utf-8", errors="replace")
    return str(value)


def decode_bytes_safe(value: Any) -> str:
    """Safely convert TEXT/BLOB values returned under raw text_factory=bytes to str."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _sqlite_ro_uri(path: Path, immutable: bool) -> str:
    encoded = quote(str(path.resolve()), safe="/:")
    if immutable:
        return f"file:{encoded}?mode=ro&immutable=1"
    return f"file:{encoded}?mode=ro"


@contextmanager
def open_readonly_db(path: Path, raw_text: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a SQLite database strictly read-only without mutating WAL/SHM files.

    Uses ``mode=ro&immutable=1`` whenever no non-empty ``-wal`` file is present so
    zero locks or files are created. Falls back to ``mode=ro`` with ``PRAGMA query_only=ON``
    when a non-empty WAL exists or immutable open fails.
    """
    wal_path = Path(f"{path}-wal")
    has_active_wal = wal_path.is_file() and os.path.getsize(wal_path) > 0

    conn: sqlite3.Connection | None = None
    try:
        if not has_active_wal:
            try:
                conn = sqlite3.connect(_sqlite_ro_uri(path, immutable=True), uri=True, timeout=5.0)
            except sqlite3.Error:
                conn = None
        if conn is None:
            conn = sqlite3.connect(_sqlite_ro_uri(path, immutable=False), uri=True, timeout=5.0)
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only = ON")
        if raw_text:
            conn.text_factory = bytes
        yield conn
    finally:
        if conn is not None:
            conn.close()


@dataclass(frozen=True)
class ContactInfo:
    """Minimal read-only contact record."""

    username: str
    remark: str = ""
    nick_name: str = ""
    alias: str = ""
    local_type: int = 0
    verify_flag: int = 0

    @property
    def display_name(self) -> str:
        return self.remark or self.nick_name or self.alias or self.username

    @property
    def chat_type(self) -> str:
        if self.username.endswith("@chatroom"):
            return "group"
        if self.username.startswith("gh_") or self.verify_flag > 0:
            return "biz"
        return "dm"


@dataclass(frozen=True)
class DatabaseInventory:
    """Discovered database files inside a decrypted WeChat 4.x directory."""

    db_dir: Path
    message_dbs: tuple[Path, ...]
    biz_message_dbs: tuple[Path, ...]
    media_dbs: tuple[Path, ...]
    contact_db: Path | None
    session_db: Path | None
    sns_db: Path | None
    solitaire_db: Path | None
    general_db: Path | None
    favorite_db: Path | None


def _find_single_db(db_dir: Path, rel_candidates: tuple[str, ...]) -> Path | None:
    for rel in rel_candidates:
        candidate = db_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _find_sharded_dbs(db_dir: Path, prefix: str) -> tuple[Path, ...]:
    found: list[tuple[int, Path]] = []
    search_dirs = [db_dir / "message", db_dir]
    seen: set[Path] = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            m = _SHARD_RE.match(entry.name)
            if m and m.group(1) == prefix:
                resolved = entry.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append((int(m.group(2)), entry))
    found.sort(key=lambda item: (item[0], item[1].name))
    return tuple(p for _, p in found)


def discover_databases(db_dir: Path) -> DatabaseInventory:
    """Discover WeChat 4.x decrypted SQLite files (supports nested or flat layouts)."""
    return DatabaseInventory(
        db_dir=db_dir,
        message_dbs=_find_sharded_dbs(db_dir, "message"),
        biz_message_dbs=_find_sharded_dbs(db_dir, "biz_message"),
        media_dbs=_find_sharded_dbs(db_dir, "media"),
        contact_db=_find_single_db(db_dir, ("contact/contact.db", "contact.db")),
        session_db=_find_single_db(db_dir, ("session/session.db", "session.db")),
        sns_db=_find_single_db(db_dir, ("sns/sns.db", "sns.db")),
        solitaire_db=_find_single_db(db_dir, ("solitaire/solitaire.db", "solitaire.db")),
        general_db=_find_single_db(db_dir, ("general/general.db", "general.db")),
        favorite_db=_find_single_db(db_dir, ("favorite/favorite.db", "favorite.db")),
    )


class WeChatStore:
    """Read-only facade over a decrypted WeChat 4.x SQLite directory."""

    def __init__(self, db_dir: Path) -> None:
        self.db_dir = db_dir
        self.inventory = discover_databases(db_dir)
        self._contacts: dict[str, ContactInfo] | None = None
        self._no_contact_titles: dict[str, str] | None = None
        self._md5_map: dict[str, str] | None = None

    def contacts(self) -> dict[str, ContactInfo]:
        """Load contact table into memory (lazy, read-only)."""
        if self._contacts is not None:
            return self._contacts
        result: dict[str, ContactInfo] = {}
        if self.inventory.contact_db and self.inventory.contact_db.is_file():
            with open_readonly_db(self.inventory.contact_db) as conn:
                for table in ("contact", "stranger"):
                    exists = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()
                    if not exists:
                        continue
                    rows = conn.execute(
                        f"SELECT username, remark, nick_name, alias, local_type, verify_flag FROM {table}"
                    ).fetchall()
                    for username, remark, nick_name, alias, local_type, verify_flag in rows:
                        if not username or username in result:
                            continue
                        result[username] = ContactInfo(
                            username=str(username),
                            remark=str(remark or ""),
                            nick_name=str(nick_name or ""),
                            alias=str(alias or ""),
                            local_type=int(local_type or 0),
                            verify_flag=int(verify_flag or 0),
                        )
        self._contacts = result
        return result

    def no_contact_titles(self) -> dict[str, str]:
        """Load fallback session titles for chats absent from contact.db."""
        if self._no_contact_titles is not None:
            return self._no_contact_titles
        result: dict[str, str] = {}
        if self.inventory.session_db and self.inventory.session_db.is_file():
            with open_readonly_db(self.inventory.session_db) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='SessionNoContactInfoTable'"
                ).fetchone()
                if exists:
                    for username, title in conn.execute(
                        "SELECT username, session_title FROM SessionNoContactInfoTable"
                    ).fetchall():
                        if username and title:
                            result[str(username)] = str(title)
        self._no_contact_titles = result
        return result

    def display_name(self, username: str) -> str:
        """Resolve best human-readable name for a WeChat username."""
        if not username:
            return ""
        contact = self.contacts().get(username)
        if contact is not None:
            return contact.display_name
        fallback = self.no_contact_titles().get(username)
        if fallback:
            return fallback
        if username == "gh_3dfda90e39d6":
            return "微信支付"
        return username

    def chat_type(self, username: str) -> str:
        """Infer chat category: group, biz, or dm."""
        contact = self.contacts().get(username)
        if contact is not None:
            return contact.chat_type
        if username.endswith("@chatroom"):
            return "group"
        if username.startswith("gh_"):
            return "biz"
        return "dm"

    def md5_to_username(self) -> dict[str, str]:
        """Build mapping from lowercase MD5(username) -> username across contacts, sessions, and Name2Id."""
        if self._md5_map is not None:
            return self._md5_map
        mapping: dict[str, str] = {}
        for username in self.contacts():
            mapping[md5_hex(username)] = username
        for username in self.no_contact_titles():
            mapping.setdefault(md5_hex(username), username)
        if self.inventory.session_db and self.inventory.session_db.is_file():
            with open_readonly_db(self.inventory.session_db) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='SessionTable'"
                ).fetchone()
                if exists:
                    for (username,) in conn.execute("SELECT username FROM SessionTable").fetchall():
                        if username:
                            mapping.setdefault(md5_hex(str(username)), str(username))
        for shard in (*self.inventory.message_dbs, *self.inventory.biz_message_dbs):
            with open_readonly_db(shard) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
                ).fetchone()
                if exists:
                    for (username,) in conn.execute("SELECT user_name FROM Name2Id").fetchall():
                        if username:
                            mapping.setdefault(md5_hex(str(username)), str(username))
        self._md5_map = mapping
        return mapping

    def load_name2id(self, conn: sqlite3.Connection) -> dict[int, str]:
        """Load rowid -> user_name map from a shard's Name2Id table."""
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'"
        ).fetchone()
        if not exists:
            return {}
        return {
            int(rowid): str(user_name)
            for rowid, user_name in conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall()
            if user_name
        }

    def list_msg_tables(self, conn: sqlite3.Connection) -> list[str]:
        """Return all Msg_* table names in a message/biz_message shard."""
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
        ).fetchall()
        return [str(r[0]) for r in rows]

    def resolve_chat(self, query: str) -> str | None:
        """Resolve a chat identifier by exact username, exact name, or substring match."""
        q = query.strip()
        if not q:
            return None

        contacts = self.contacts()
        if q in contacts:
            return q

        # Check sessions / Name2Id exact match (e.g. gh_3dfda90e39d6 or unknown group)
        if q in self.no_contact_titles():
            return q
        all_known = set(self.md5_to_username().values())
        if q in all_known:
            return q

        ql = q.lower()
        # Exact case-insensitive match on remark / nick_name / alias
        for c in contacts.values():
            if ql in (c.remark.lower(), c.nick_name.lower(), c.alias.lower()):
                return c.username
        for uname, title in self.no_contact_titles().items():
            if title.lower() == ql:
                return uname

        # Substring match prioritizing remark, then nick_name, then alias, then username
        scored: list[tuple[int, str]] = []
        for c in contacts.values():
            if ql in c.remark.lower():
                scored.append((0, c.username))
            elif ql in c.nick_name.lower():
                scored.append((1, c.username))
            elif ql in c.alias.lower():
                scored.append((2, c.username))
            elif ql in c.username.lower():
                scored.append((3, c.username))
        for uname, title in self.no_contact_titles().items():
            if ql in title.lower():
                scored.append((1, uname))
        if scored:
            scored.sort(key=lambda item: (item[0], item[1]))
            return scored[0][1]
        return None

    def find_chat_shards(self, username: str, include_biz: bool = True) -> list[tuple[Path, str]]:
        """Locate all (shard_path, table_name) pairs holding messages for a chat."""
        table_name = f"Msg_{md5_hex(username)}"
        shards = list(self.inventory.message_dbs)
        if include_biz:
            shards.extend(self.inventory.biz_message_dbs)

        matches: list[tuple[Path, str]] = []
        for shard in shards:
            with open_readonly_db(shard) as conn:
                row = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                if row:
                    matches.append((shard, table_name))
        return matches
