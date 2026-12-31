"""Tests for per-bot SQLite DatabaseManager isolation and TicketRepository safety."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    import sqlalchemy  # noqa: F401

    HAS_SQLALCHEMY = True
except ImportError:
    HAS_SQLALCHEMY = False


@unittest.skipUnless(HAS_SQLALCHEMY, "SQLAlchemy is not installed in this interpreter")
class TestDatabaseIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_db_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_three_bots_isolated_with_same_user_and_thread_ids(self) -> None:
        from kf_bots.database import DatabaseManager, TicketRepository

        managers = [
            DatabaseManager("bot1", self.tmp / "bot1" / "business.sqlite3"),
            DatabaseManager("bot2", self.tmp / "bot2" / "business.sqlite3"),
            DatabaseManager("bot3", self.tmp / "bot3" / "business.sqlite3"),
        ]
        groups = (-1001000000001, -1001000000002, -1001000000003)
        repos = []
        for mgr, gid in zip(managers, groups):
            mgr.init_schema()
            self.addCleanup(mgr.dispose)
            repos.append(TicketRepository(mgr, admin_group_id=gid))

        # Verify WAL mode is active
        conn = sqlite3.connect(str(self.tmp / "bot1" / "business.sqlite3"))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
        finally:
            conn.close()

        # Same Telegram user_id=77777 contacts all 3 bots and gets different topics/states
        for idx, repo in enumerate(repos, start=1):
            repo.upsert_user(
                user_id=77777,
                first_name=f"UserBot{idx}",
                last_name=None,
                username="same_user",
            )
            repo.set_user_thread_id(77777, 100 + idx)
            repo.set_topic_status(100 + idx, "closed" if idx == 2 else "opened")

        self.assertEqual(repos[0].get_user_by_id(77777).message_thread_id, 101)
        self.assertEqual(repos[1].get_user_by_id(77777).message_thread_id, 102)
        self.assertEqual(repos[2].get_user_by_id(77777).message_thread_id, 103)

        self.assertEqual(repos[0].get_topic_status(101), "opened")
        self.assertEqual(repos[1].get_topic_status(102), "closed")
        self.assertEqual(repos[2].get_topic_status(103), "opened")

    def test_message_map_prevents_cross_user_quote_collision(self) -> None:
        from kf_bots.database import DatabaseManager, TicketRepository

        mgr = DatabaseManager("bot1", self.tmp / "bot1" / "business.sqlite3")
        mgr.init_schema()
        self.addCleanup(mgr.dispose)
        repo = TicketRepository(mgr, admin_group_id=-1001000000001)

        # User A and User B both have private chat message_id=10
        repo.save_message_map(user_id=1001, user_chat_message_id=10, group_chat_message_id=501)
        repo.save_message_map(user_id=2002, user_chat_message_id=10, group_chat_message_id=602)

        self.assertEqual(repo.find_group_message_id(user_id=1001, user_chat_message_id=10), 501)
        self.assertEqual(repo.find_group_message_id(user_id=2002, user_chat_message_id=10), 602)
        self.assertEqual(repo.find_user_message_id(user_id=1001, group_chat_message_id=501), 10)
        self.assertIsNone(repo.find_user_message_id(user_id=1001, group_chat_message_id=602))

    def test_legacy_null_chat_id_formn_status_compatibility(self) -> None:
        from kf_bots.database import DatabaseManager, FormnStatus, TicketRepository

        mgr = DatabaseManager("bot1", self.tmp / "bot1" / "business.sqlite3")
        mgr.init_schema()
        self.addCleanup(mgr.dispose)
        repo = TicketRepository(mgr, admin_group_id=-1001000000001)

        # Simulate legacy row with chat_id IS NULL
        with mgr.session_scope() as session:
            session.add(FormnStatus(chat_id=None, message_thread_id=88, status="opened"))

        self.assertEqual(repo.get_topic_status(88), "opened")
        repo.set_topic_status(88, "closed")
        self.assertEqual(repo.get_topic_status(88), "closed")

        # Verify chat_id was backfilled
        with mgr.session_scope() as session:
            row = session.query(FormnStatus).filter(FormnStatus.message_thread_id == 88).first()
            self.assertEqual(row.chat_id, -1001000000001)

    def test_session_scope_recovers_cleanly_after_exception(self) -> None:
        from kf_bots.database import DatabaseManager, TicketRepository, User

        mgr = DatabaseManager("bot1", self.tmp / "bot1" / "business.sqlite3")
        mgr.init_schema()
        self.addCleanup(mgr.dispose)
        repo = TicketRepository(mgr, admin_group_id=-1001000000001)

        repo.upsert_user(user_id=555, first_name="First", last_name=None, username=None)

        # Trigger duplicate unique key error inside session_scope
        with self.assertRaises(Exception):
            with mgr.session_scope() as session:
                session.add(User(user_id=555, first_name="Dup"))

        # Subsequent operations must succeed cleanly (no PendingRollbackError)
        rec = repo.upsert_user(user_id=666, first_name="Second", last_name=None, username=None)
        self.assertEqual(rec.user_id, 666)


if __name__ == "__main__":
    unittest.main()
