"""Thread-safe shared persistent store for global bans and dynamic ad words.

All bot instances in the process share ONE GlobalFilterEngine and ONE GlobalFilterStateStore:
- When Bot1 auto-bans a spammer or an admin runs /ban or /addword in any bot's admin group,
  the update takes effect immediately in memory across ALL bots and persists in SQLite WAL.
- Static rules from config/common/filters.yaml remain clean and untouched on disk while
  dynamic additions/removals overlay seamlessly on top.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class BanRecord:
    user_id: int
    reason: str
    source_bot: str
    sample_text: str
    banned_by: int | None
    banned_at: float


class GlobalFilterStateStore:
    """Shared in-memory + SQLite WAL store for cross-bot blacklist and ad words."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

        self._banned: dict[int, BanRecord] = {}
        self._unbanned_overrides: set[int] = set()
        self._added_words: set[str] = set()
        self._removed_words: set[str] = set()
        self._effective_words_cache: dict[tuple[str, ...], tuple[str, ...]] = {}

        if self.db_path is not None:
            self._init_db()
            self._load_all()

    def _init_db(self) -> None:
        assert self.db_path is not None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS global_banned_users (
                user_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL,
                source_bot TEXT NOT NULL,
                sample_text TEXT NOT NULL DEFAULT '',
                banned_by INTEGER,
                banned_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS global_unbanned_overrides (
                user_id INTEGER PRIMARY KEY,
                unbanned_by INTEGER,
                unbanned_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS global_ad_words (
                word TEXT PRIMARY KEY,
                added_by INTEGER,
                source_bot TEXT NOT NULL,
                added_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS global_removed_ad_words (
                word TEXT PRIMARY KEY,
                removed_by INTEGER,
                removed_at REAL NOT NULL
            );
            """
        )
        conn.commit()
        self._conn = conn

    def _load_all(self) -> None:
        assert self._conn is not None
        with self._lock:
            cur = self._conn.cursor()
            self._banned.clear()
            for row in cur.execute(
                "SELECT user_id, reason, source_bot, sample_text, banned_by, banned_at "
                "FROM global_banned_users"
            ):
                rec = BanRecord(
                    user_id=int(row[0]),
                    reason=str(row[1]),
                    source_bot=str(row[2]),
                    sample_text=str(row[3] or ""),
                    banned_by=int(row[4]) if row[4] is not None else None,
                    banned_at=float(row[5]),
                )
                self._banned[rec.user_id] = rec

            self._unbanned_overrides = {
                int(r[0]) for r in cur.execute("SELECT user_id FROM global_unbanned_overrides")
            }
            self._added_words = {
                str(r[0]) for r in cur.execute("SELECT word FROM global_ad_words")
            }
            self._removed_words = {
                str(r[0]) for r in cur.execute("SELECT word FROM global_removed_ad_words")
            }
            self._effective_words_cache.clear()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    # ---- Global Blacklist ----

    def is_banned(self, user_id: int, *, static_blocked: frozenset[int] = frozenset()) -> bool:
        uid = int(user_id)
        with self._lock:
            if uid in self._banned:
                return True
            if uid in static_blocked and uid not in self._unbanned_overrides:
                return True
            return False

    def ban_user(
        self,
        user_id: int,
        *,
        reason: str,
        source_bot: str,
        sample_text: str = "",
        banned_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Globally ban a user across all bots. Returns True if newly added."""
        uid = int(user_id)
        ts = float(now if now is not None else time.time())
        clean_reason = (reason or "违反广告过滤规则").strip()[:240]
        clean_sample = (sample_text or "").strip()[:300]
        rec = BanRecord(
            user_id=uid,
            reason=clean_reason,
            source_bot=str(source_bot or "system"),
            sample_text=clean_sample,
            banned_by=int(banned_by) if banned_by is not None else None,
            banned_at=ts,
        )
        with self._lock:
            newly_banned = uid not in self._banned
            self._banned[uid] = rec
            self._unbanned_overrides.discard(uid)
            if self._conn is not None:
                self._conn.execute(
                    "INSERT INTO global_banned_users "
                    "(user_id, reason, source_bot, sample_text, banned_by, banned_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET "
                    "reason=excluded.reason, source_bot=excluded.source_bot, "
                    "sample_text=excluded.sample_text, banned_by=excluded.banned_by, "
                    "banned_at=excluded.banned_at",
                    (
                        rec.user_id,
                        rec.reason,
                        rec.source_bot,
                        rec.sample_text,
                        rec.banned_by,
                        rec.banned_at,
                    ),
                )
                self._conn.execute(
                    "DELETE FROM global_unbanned_overrides WHERE user_id = ?",
                    (uid,),
                )
                self._conn.commit()
            return newly_banned

    def unban_user(
        self,
        user_id: int,
        *,
        static_blocked: frozenset[int] = frozenset(),
        unbanned_by: int | None = None,
        now: float | None = None,
    ) -> bool:
        """Remove a user from the global ban list. Returns True if user was banned."""
        uid = int(user_id)
        ts = float(now if now is not None else time.time())
        with self._lock:
            was_dynamic = self._banned.pop(uid, None) is not None
            was_static = uid in static_blocked and uid not in self._unbanned_overrides
            if was_static:
                self._unbanned_overrides.add(uid)
            if self._conn is not None:
                self._conn.execute(
                    "DELETE FROM global_banned_users WHERE user_id = ?", (uid,)
                )
                if was_static:
                    self._conn.execute(
                        "INSERT INTO global_unbanned_overrides (user_id, unbanned_by, unbanned_at) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(user_id) DO UPDATE SET "
                        "unbanned_by=excluded.unbanned_by, unbanned_at=excluded.unbanned_at",
                        (uid, int(unbanned_by) if unbanned_by is not None else None, ts),
                    )
                self._conn.commit()
            return was_dynamic or was_static

    def get_ban_record(self, user_id: int) -> BanRecord | None:
        with self._lock:
            return self._banned.get(int(user_id))

    def list_banned_users(
        self,
        *,
        static_blocked: frozenset[int] = frozenset(),
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[BanRecord], int]:
        with self._lock:
            records = list(self._banned.values())
            for uid in sorted(static_blocked):
                if uid not in self._banned and uid not in self._unbanned_overrides:
                    records.append(
                        BanRecord(
                            user_id=uid,
                            reason="静态配置黑名单 (filters.yaml)",
                            source_bot="config",
                            sample_text="",
                            banned_by=None,
                            banned_at=0.0,
                        )
                    )
            records.sort(key=lambda r: (r.banned_at, r.user_id), reverse=True)
            total = len(records)
            return records[offset : offset + limit], total

    # ---- Global Dynamic Ad Words ----

    def get_effective_contains_words(
        self, static_words: tuple[str, ...]
    ) -> tuple[str, ...]:
        with self._lock:
            cached = self._effective_words_cache.get(static_words)
            if cached is not None:
                return cached
            merged: list[str] = []
            seen: set[str] = set()
            for w in static_words:
                lw = w.strip().lower()
                if lw and lw not in self._removed_words and lw not in seen:
                    merged.append(lw)
                    seen.add(lw)
            for w in sorted(self._added_words):
                if w and w not in seen:
                    merged.append(w)
                    seen.add(w)
            result = tuple(merged)
            self._effective_words_cache[static_words] = result
            return result

    def add_ad_word(
        self,
        word: str,
        *,
        source_bot: str,
        added_by: int | None = None,
        static_words: Iterable[str] = (),
        now: float | None = None,
    ) -> bool:
        """Add a global ad contains-word. Returns True if newly enabled."""
        norm = word.strip().lower()
        if not norm:
            return False
        ts = float(now if now is not None else time.time())
        static_set = {w.strip().lower() for w in static_words}
        with self._lock:
            already_active = (norm in self._added_words) or (
                norm in static_set and norm not in self._removed_words
            )
            self._removed_words.discard(norm)
            if norm not in static_set:
                self._added_words.add(norm)
            self._effective_words_cache.clear()
            if self._conn is not None:
                self._conn.execute(
                    "DELETE FROM global_removed_ad_words WHERE word = ?", (norm,)
                )
                if norm not in static_set:
                    self._conn.execute(
                        "INSERT INTO global_ad_words (word, added_by, source_bot, added_at) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(word) DO UPDATE SET "
                        "added_by=excluded.added_by, source_bot=excluded.source_bot, "
                        "added_at=excluded.added_at",
                        (
                            norm,
                            int(added_by) if added_by is not None else None,
                            str(source_bot or "system"),
                            ts,
                        ),
                    )
                self._conn.commit()
            return not already_active

    def remove_ad_word(
        self,
        word: str,
        *,
        removed_by: int | None = None,
        static_words: Iterable[str] = (),
        now: float | None = None,
    ) -> bool:
        """Remove a global ad contains-word (works for both dynamic and static words)."""
        norm = word.strip().lower()
        if not norm:
            return False
        ts = float(now if now is not None else time.time())
        static_set = {w.strip().lower() for w in static_words}
        with self._lock:
            was_dynamic = norm in self._added_words
            was_static = norm in static_set and norm not in self._removed_words
            if not (was_dynamic or was_static):
                return False
            self._added_words.discard(norm)
            if was_static:
                self._removed_words.add(norm)
            self._effective_words_cache.clear()
            if self._conn is not None:
                self._conn.execute("DELETE FROM global_ad_words WHERE word = ?", (norm,))
                if was_static:
                    self._conn.execute(
                        "INSERT INTO global_removed_ad_words (word, removed_by, removed_at) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(word) DO UPDATE SET "
                        "removed_by=excluded.removed_by, removed_at=excluded.removed_at",
                        (norm, int(removed_by) if removed_by is not None else None, ts),
                    )
                self._conn.commit()
            return True
