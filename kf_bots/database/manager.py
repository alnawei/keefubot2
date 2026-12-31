"""Per-bot SQLAlchemy Engine & short-lived session_scope manager."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, TypeVar

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

log = logging.getLogger(__name__)
T = TypeVar("T")

NON_DESTRUCTIVE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_message_map_user_umsg "
    "ON message_map (user_id, user_chat_message_id)",
    "CREATE INDEX IF NOT EXISTS idx_message_map_user_gmsg "
    "ON message_map (user_id, group_chat_message_id)",
    "CREATE INDEX IF NOT EXISTS idx_formn_status_chat_thread "
    "ON formn_status (chat_id, message_thread_id)",
    "CREATE INDEX IF NOT EXISTS idx_media_group_chat_gid "
    "ON media_group_message (chat_id, media_group_id)",
)


class DatabaseManager:
    """Owns an isolated SQLite database engine and session factory for a single bot."""

    def __init__(self, bot_id: str, db_path: str | Path):
        self.bot_id = bot_id
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.engine: Engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )
        self._install_sqlite_pragmas(self.engine)
        self._session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            future=True,
        )

    @staticmethod
    def _install_sqlite_pragmas(engine: Engine) -> None:
        @event.listens_for(engine, "connect")
        def _set_pragmas(dbapi_conn, _connection_record) -> None:
            cursor = dbapi_conn.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    def init_schema(self) -> None:
        """Create missing tables and non-destructive indexes without altering existing data."""
        Base.metadata.create_all(bind=self.engine)
        with self.engine.begin() as conn:
            for ddl in NON_DESTRUCTIVE_INDEXES:
                conn.execute(text(ddl))
        log.debug("Initialized SQLite schema for %s at %s", self.bot_id, self.db_path)

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """Provide a transactional short-lived Session with guaranteed rollback & close."""
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    async def run(self, fn: Callable[..., T], *args, **kwargs) -> T:
        """Execute synchronous DB work off the asyncio event loop."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    def dispose(self) -> None:
        """Dispose all pooled DB connections on shutdown."""
        self.engine.dispose()
        log.debug("Disposed database engine for %s", self.bot_id)
