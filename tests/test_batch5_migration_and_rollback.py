"""Batch 5 security audit tests for SQLite WAL migration and post-traffic data rollback."""

from __future__ import annotations

import json
import pickle
import shutil
import sqlite3
import tarfile
import tempfile
import unittest
from pathlib import Path

from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.queue import DurableUpdateQueue
from scripts.migrate_legacy_data import (
    export_new_data_for_controlled_rollback,
    migrate_bot_legacy_data,
    sha256_file,
)


class TestBatch5WALMigrationAndControlledRollback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_b5_mig_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _create_uncheckpointed_wal_legacy_env(self) -> tuple[Path, Path, Path, Path]:
        legacy_dir = self.tmp / "legacy_online"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        biz_db = legacy_dir / "db.sqlite3"
        inbox_db = legacy_dir / "durable_inbox.sqlite3"
        pkl_file = legacy_dir / "interactive-bot.pickle"

        # 1. Build legacy business DB in WAL mode with wal_autocheckpoint=0
        # so committed rows remain ONLY in db.sqlite3-wal!
        conn = sqlite3.connect(str(biz_db))
        conn.executescript(
            """
            CREATE TABLE media_group_message (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                message_id INTEGER,
                media_group_id INTEGER,
                is_header BOOLEAN,
                caption_html VARCHAR(65536)
            );
            CREATE TABLE formn_status (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                message_thread_id INTEGER,
                status VARCHAR(64)
            );
            CREATE TABLE message_map (
                id INTEGER PRIMARY KEY,
                user_chat_message_id INTEGER,
                group_chat_message_id INTEGER,
                user_id INTEGER
            );
            CREATE TABLE user (
                id INTEGER PRIMARY KEY,
                user_id INTEGER UNIQUE,
                first_name VARCHAR(64),
                last_name VARCHAR(64),
                username VARCHAR(64),
                is_premium BOOLEAN,
                updated_at DATETIME,
                message_thread_id INTEGER DEFAULT 0
            );
            """
        )
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO user (user_id, first_name, username, message_thread_id) VALUES (10001, 'WalUser', 'wal_u', 401)"
        )
        conn.execute(
            "INSERT INTO message_map (user_chat_message_id, group_chat_message_id, user_id) VALUES (5, 505, 10001)"
        )
        conn.execute(
            "INSERT INTO formn_status (chat_id, message_thread_id, status) VALUES (NULL, 401, 'opened')"
        )
        conn.commit()
        # Keep connection open briefly to snapshot WAL state? Even after close,
        # simulate crash/uncheckpointed WAL by copying -wal before normal close checkpoints it!
        wal_bytes = Path(f"{biz_db}-wal").read_bytes()
        shm_path = Path(f"{biz_db}-shm")
        shm_bytes = shm_path.read_bytes() if shm_path.exists() else b""
        main_bytes = biz_db.read_bytes()
        conn.close()

        # Re-materialize exact un-checkpointed cold state (main without WAL rows + non-empty -wal!)
        biz_db.write_bytes(main_bytes)
        Path(f"{biz_db}-wal").write_bytes(wal_bytes)
        if shm_bytes:
            shm_path.write_bytes(shm_bytes)
        self.assertGreater(Path(f"{biz_db}-wal").stat().st_size, 0)

        # 2. Build legacy durable_inbox.sqlite3 with un-checkpointed WAL rows as well
        ic = sqlite3.connect(str(inbox_db))
        ic.execute("PRAGMA journal_mode=WAL")
        ic.execute("PRAGMA wal_autocheckpoint=0")
        ic.executescript(
            """
            CREATE TABLE inbox (
                update_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_at REAL NOT NULL DEFAULT 0,
                lease_until REAL NOT NULL DEFAULT 0,
                last_error TEXT,
                received_at REAL NOT NULL,
                processed_at REAL
            );
            CREATE TABLE queue_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                next_offset INTEGER
            );
            """
        )
        ic.commit()
        ic.execute("INSERT INTO queue_state (id, next_offset) VALUES (1, 90002)")
        ic.execute(
            "INSERT INTO inbox (update_id, payload, status, received_at) VALUES (90001, '{\"update_id\":90001}', 'pending', 1700000000.0)"
        )
        ic.commit()
        i_wal = Path(f"{inbox_db}-wal").read_bytes()
        i_main = inbox_db.read_bytes()
        ic.close()
        inbox_db.write_bytes(i_main)
        Path(f"{inbox_db}-wal").write_bytes(i_wal)
        self.assertGreater(Path(f"{inbox_db}-wal").stat().st_size, 0)

        # 3. Build consistent legacy PicklePersistence file
        with open(pkl_file, "wb") as fp:
            pickle.dump(
                {
                    "user_data": {10001: {"is_human": True}},
                    "bot_data": {"image|XyZ12": "AgAC_legacy_file_id"},
                    "chat_data": {},
                    "callback_data": None,
                    "conversations": {},
                },
                fp,
            )

        return legacy_dir, biz_db, inbox_db, pkl_file

    def test_uncheckpointed_wal_frames_folded_without_touching_legacy_dir(self) -> None:
        legacy_dir, biz_db, inbox_db, pkl_file = self._create_uncheckpointed_wal_legacy_env()

        before_files = sorted(p.name for p in legacy_dir.iterdir())
        before_hashes = {p.name: sha256_file(p) for p in legacy_dir.iterdir() if p.is_file()}

        target_root = self.tmp / "new_data"
        backup_dir = self.tmp / "backups"

        report = migrate_bot_legacy_data(
            bot_id="bot2",
            target_data_root=target_root,
            backup_dir=backup_dir,
            legacy_business_db=biz_db,
            legacy_durable_inbox=inbox_db,
            legacy_pickle=pkl_file,
        )

        # 1. Legacy directory & every single file/WAL hash are 100% untouched (no -shm created!)
        after_files = sorted(p.name for p in legacy_dir.iterdir())
        after_hashes = {p.name: sha256_file(p) for p in legacy_dir.iterdir() if p.is_file()}
        self.assertEqual(after_files, before_files)
        self.assertEqual(after_hashes, before_hashes)

        # 2. All committed un-checkpointed WAL rows exist in migrated target DBs
        migrated_biz = target_root / "bot2" / "business.sqlite3"
        db_mgr = DatabaseManager("bot2", migrated_biz)
        db_mgr.init_schema()
        self.addCleanup(db_mgr.dispose)
        repo = TicketRepository(db_mgr, admin_group_id=-1001000000002)

        user = repo.get_user_by_id(10001)
        self.assertIsNotNone(user)
        self.assertEqual(user.first_name, "WalUser")
        self.assertEqual(user.message_thread_id, 401)
        self.assertEqual(repo.find_group_message_id(user_id=10001, user_chat_message_id=5), 505)
        self.assertEqual(repo.get_topic_status(401), "opened")

        migrated_inbox = target_root / "bot2" / "durable_inbox.sqlite3"
        q = DurableUpdateQueue(
            bot_id="bot2",
            db_path=migrated_inbox,
            update_deserializer=lambda p, _b: p,
        )
        self.addCleanup(q.close)
        self.assertEqual(q._get_offset_sync(), 90002)
        claimed = q._claim_one_sync()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["update_id"], 90001)

        # 3. Backup archive contains manifest.json + business + WAL + inbox + WAL + pickle consistently
        with tarfile.open(report.backup_archive, "r:gz") as tar:
            names = set(tar.getnames())
            self.assertIn("manifest.json", names)
            self.assertIn("db.sqlite3", names)
            self.assertIn("db.sqlite3-wal", names)
            self.assertIn("durable_inbox.sqlite3", names)
            self.assertIn("durable_inbox.sqlite3-wal", names)
            self.assertIn("interactive-bot.pickle", names)
            manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))
            self.assertEqual(manifest["bot_id"], "bot2")

    def test_post_traffic_controlled_rollback_export_preserves_new_tickets_and_legacy_compat(self) -> None:
        legacy_dir, biz_db, inbox_db, pkl_file = self._create_uncheckpointed_wal_legacy_env()
        target_root = self.tmp / "new_data"
        backup_dir = self.tmp / "backups"

        migrate_bot_legacy_data(
            bot_id="bot2",
            target_data_root=target_root,
            backup_dir=backup_dir,
            legacy_business_db=biz_db,
            legacy_durable_inbox=inbox_db,
            legacy_pickle=pkl_file,
        )

        # Simulate new architecture serving live traffic and creating NEW user/ticket/map/offset
        db_mgr = DatabaseManager("bot2", target_root / "bot2" / "business.sqlite3")
        db_mgr.init_schema()
        repo = TicketRepository(db_mgr, admin_group_id=-1001000000002)
        repo.upsert_user(user_id=20002, first_name="NewLiveUser", last_name=None, username="live2")
        repo.set_user_thread_id(20002, 999)
        repo.set_topic_status(999, "opened")
        repo.save_message_map(user_id=20002, user_chat_message_id=1, group_chat_message_id=888)
        db_mgr.dispose()

        q = DurableUpdateQueue(
            bot_id="bot2",
            db_path=target_root / "bot2" / "durable_inbox.sqlite3",
            update_deserializer=lambda p, _b: p,
        )
        q._persist_batch_sync([type("U", (), {"update_id": 90005, "to_dict": lambda self: {"update_id": 90005}})()])
        q.close()

        # Execute controlled maintenance-window rollback export (never touches legacy_dir)
        legacy_biz_sha_before = sha256_file(biz_db)
        exp = export_new_data_for_controlled_rollback(
            bot_id="bot2",
            new_data_root=target_root,
            export_root=self.tmp / "rollback_exports",
        )

        # 1. Legacy files STILL untouched
        self.assertEqual(sha256_file(biz_db), legacy_biz_sha_before)
        # 2. Exported bundle contains BOTH legacy user (10001) and new live user (20002)
        self.assertEqual(exp.business_row_counts["user"], 2)
        self.assertEqual(exp.business_row_counts["message_map"], 2)
        self.assertEqual(exp.inbox_next_offset, 90006)
        self.assertTrue(exp.pickle_verified)

        # 3. Verify exported db.sqlite3 preserves exact legacy SQL table & column schema
        exported_db = Path(exp.export_dir) / "db.sqlite3"
        vconn = sqlite3.connect(str(exported_db))
        try:
            users = {
                int(uid): int(tid)
                for uid, tid in vconn.execute("SELECT user_id, message_thread_id FROM user").fetchall()
            }
            self.assertEqual(users, {10001: 401, 20002: 999})
            map_count = int(vconn.execute("SELECT COUNT(*) FROM message_map").fetchone()[0])
            self.assertEqual(map_count, 2)
        finally:
            vconn.close()


if __name__ == "__main__":
    unittest.main()
