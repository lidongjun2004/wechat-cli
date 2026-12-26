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
class ChatCandidate:
    """Ranked candidate returned when resolving a chat query."""

    username: str
    display_name: str
    chat_type: str
    match_rank: int
    last_timestamp: int
    has_session: bool


@dataclass(frozen=True)
class DatabaseInventory:
    """Discovered database files inside a decrypted WeChat 4.x directory."""

    db_dir: Path
    message_dbs: tuple[Path, ...]
    biz_message_dbs: tuple[Path, ...]
    media_dbs: tuple[Path, ...]
    fts_db: Path | None
    contact_db: Path | None
    session_db: Path | None
    sns_db: Path | None
    solitaire_db: Path | None
    general_db: Path | None
    favorite_db: Path | None
    hardlink_db: Path | None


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
        fts_db=_find_single_db(db_dir, ("message/message_fts.db", "message_fts.db")),
        contact_db=_find_single_db(db_dir, ("contact/contact.db", "contact.db")),
        session_db=_find_single_db(db_dir, ("session/session.db", "session.db")),
        sns_db=_find_single_db(db_dir, ("sns/sns.db", "sns.db")),
        solitaire_db=_find_single_db(db_dir, ("solitaire/solitaire.db", "solitaire.db")),
        general_db=_find_single_db(db_dir, ("general/general.db", "general.db")),
        favorite_db=_find_single_db(db_dir, ("favorite/favorite.db", "favorite.db")),
        hardlink_db=_find_single_db(db_dir, ("hardlink/hardlink.db", "hardlink.db")),
    )


class WeChatStore:
    """Read-only facade over a decrypted WeChat 4.x SQLite directory."""

    def __init__(self, db_dir: Path) -> None:
        self.db_dir = db_dir
        self.inventory = discover_databases(db_dir)
        self._contacts: dict[str, ContactInfo] | None = None
        self._no_contact_titles: dict[str, str] | None = None
        self._session_activity: dict[str, int] | None = None
        self._md5_map: dict[str, str] | None = None
        self._table_shard_index: dict[str, list[Path]] | None = None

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

    def session_activity(self) -> dict[str, int]:
        """Return mapping of session username -> last_timestamp from session.db."""
        if self._session_activity is not None:
            return self._session_activity
        result: dict[str, int] = {}
        if self.inventory.session_db and self.inventory.session_db.is_file():
            with open_readonly_db(self.inventory.session_db) as conn:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='SessionTable'"
                ).fetchone()
                if exists:
                    for username, last_ts, sort_ts in conn.execute(
                        "SELECT username, last_timestamp, sort_timestamp FROM SessionTable"
                    ).fetchall():
                        if username:
                            result[str(username)] = int(last_ts or sort_ts or 0)
        self._session_activity = result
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
        if username in {
            "brandservicesessionholder",
            "brandsessionholder",
            "notifymessage",
            "newsapp",
            "weixin",
            "tmessage",
            "qmessage",
            "qqmail",
            "fmessage",
            "floatbottle",
            "medianote",
            "mphelper",
        }:
            return "biz"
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
        for username in self.session_activity():
            mapping.setdefault(md5_hex(username), username)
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

    def table_shard_index(self) -> dict[str, list[Path]]:
        """Build lazy index of Msg_<md5> -> list of shard paths containing that table."""
        if self._table_shard_index is not None:
            return self._table_shard_index
        index: dict[str, list[Path]] = {}
        for shard in (*self.inventory.message_dbs, *self.inventory.biz_message_dbs):
            with open_readonly_db(shard) as conn:
                for tname in self.list_msg_tables(conn):
                    index.setdefault(tname, []).append(shard)
        self._table_shard_index = index
        return index

    def resolve_chat_candidates(
        self,
        query: str,
        exact: bool = False,
        require_messages: bool = False,
    ) -> list[ChatCandidate]:
        """Return ranked chat candidates ordered by match specificity and session recency."""
        q = query.strip()
        if not q:
            return []

        contacts = self.contacts()
        no_contact = self.no_contact_titles()
        activity = self.session_activity()
        msg_tables = self.table_shard_index() if require_messages else None

        def _has_msg(uname: str) -> bool:
            if msg_tables is None:
                return True
            return f"Msg_{md5_hex(uname)}" in msg_tables

        # 0. Exact username match (always rank 0)
        all_known = set(contacts) | set(no_contact) | set(activity)
        if q in all_known or (q == "gh_3dfda90e39d6"):
            return [
                ChatCandidate(
                    username=q,
                    display_name=self.display_name(q),
                    chat_type=self.chat_type(q),
                    match_rank=0,
                    last_timestamp=activity.get(q, 0),
                    has_session=q in activity,
                )
            ]

        ql = q.lower()
        candidates: list[ChatCandidate] = []
        seen: set[str] = set()

        def _add(uname: str, rank: int) -> None:
            if uname in seen:
                return
            if require_messages and not _has_msg(uname):
                return
            seen.add(uname)
            candidates.append(
                ChatCandidate(
                    username=uname,
                    display_name=self.display_name(uname),
                    chat_type=self.chat_type(uname),
                    match_rank=rank,
                    last_timestamp=activity.get(uname, 0),
                    has_session=uname in activity,
                )
            )

        # Rank 1: exact case-insensitive match on remark / nick_name / alias / no_contact title
        for c in contacts.values():
            if ql in (c.remark.lower(), c.nick_name.lower(), c.alias.lower()):
                _add(c.username, 1)
        for uname, title in no_contact.items():
            if title.lower() == ql:
                _add(uname, 1)
        if ql == "微信支付":
            _add("gh_3dfda90e39d6", 1)

        if not exact and not candidates:
            # Rank 2: substring match on remark / display title
            # Rank 3: substring match on nick_name / alias / username
            for c in contacts.values():
                if ql in c.remark.lower():
                    _add(c.username, 2)
                elif ql in c.nick_name.lower() or ql in c.alias.lower():
                    _add(c.username, 3)
                elif ql in c.username.lower():
                    _add(c.username, 4)
            for uname, title in no_contact.items():
                if ql in title.lower():
                    _add(uname, 2)
            for uname in activity:
                if ql in uname.lower():
                    _add(uname, 4)

        # Prioritize active sessions (with messages) and most recent last_timestamp
        candidates.sort(
            key=lambda c: (
                c.match_rank,
                0 if c.has_session else 1,
                -c.last_timestamp,
                c.display_name,
                c.username,
            )
        )
        return candidates

    def resolve_chat(self, query: str, exact: bool = False) -> str | None:
        """Resolve best single chat username (active sessions prioritized)."""
        cands = self.resolve_chat_candidates(query, exact=exact, require_messages=False)
        return cands[0].username if cands else None

    def find_chat_shards(self, username: str, include_biz: bool = True) -> list[tuple[Path, str]]:
        """Locate all (shard_path, table_name) pairs holding messages for a chat."""
        table_name = f"Msg_{md5_hex(username)}"
        shards = self.table_shard_index().get(table_name, [])
        if not include_biz:
            shards = [p for p in shards if not p.name.startswith("biz_message_")]
        return [(shard, table_name) for shard in shards]
