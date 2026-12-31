"""Cross-version Update queue compatibility & independent rollback audit tests for Bot1, Bot2, Bot3.

Simulates Telegram Bot API's exact server-side getUpdates(offset=N) acknowledgment semantics
(all updates with update_id < N are permanently discarded on Telegram servers) and tests
Bot1, Bot2, and Bot3 INDEPENDENTLY without substituting Bot2 results for Bot1/Bot3.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from kf_bots.queue import DurableUpdateQueue as NewDurableUpdateQueue
from scripts.migrate_legacy_data import (
    export_new_data_for_controlled_rollback,
    export_unprocessed_updates,
    inspect_queue_rollback_safety,
    rollback_bot_migration,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeTelegramServerQueue:
    """Faithful simulator of Telegram Bot API getUpdates(offset) server-side deletion."""

    def __init__(self, initial_updates: list[dict[str, Any]]):
        self._updates: list[dict[str, Any]] = list(initial_updates)

    def get_updates(self, offset: int | None = None) -> list[dict[str, Any]]:
        if offset is not None:
            # Per Telegram Bot API spec: offset acknowledges & deletes all updates < offset
            self._updates = [u for u in self._updates if int(u["update_id"]) >= int(offset)]
        return list(self._updates)

    def remaining_ids(self) -> list[int]:
        return [int(u["update_id"]) for u in self._updates]


def _make_update_payload(update_id: int, user_id: int, username: str, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1700000000,
            "chat": {"id": user_id, "type": "private", "first_name": username},
            "from": {"id": user_id, "is_bot": False, "first_name": username, "username": username},
            "text": text,
        },
    }


class _WrappedUpdate:
    def __init__(self, data: dict[str, Any]):
        self.update_id = int(data["update_id"])
        self._data = data

    def to_dict(self) -> dict[str, Any]:
        return dict(self._data)


class _LegacyBot2QueueSQLReader:
    """Exact SQLite query contract of legacy Bot2 durable_queue.py (inbox + queue_state)."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    def get_offset(self) -> int | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT next_offset FROM queue_state WHERE id = 1").fetchone()
            return int(row[0]) if row and row[0] is not None else None

    def claim_and_complete_all_ready(self) -> list[int]:
        now = time.time()
        claimed: list[int] = []
        with sqlite3.connect(self.db_path) as conn:
            while True:
                row = conn.execute(
                    """
                    SELECT update_id FROM inbox
                    WHERE (status = 'pending' AND next_retry_at <= ?)
                       OR (status = 'processing' AND lease_until <= ?)
                    ORDER BY update_id
                    LIMIT 1
                    """,
                    (now, now),
                ).fetchone()
                if row is None:
                    break
                uid = int(row[0])
                conn.execute(
                    "UPDATE inbox SET status = 'done', processed_at = ?, lease_until = 0 WHERE update_id = ?",
                    (now, uid),
                )
                claimed.append(uid)
            conn.commit()
        return claimed


class TestCrossVersionUpdateQueueRollback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_qcompat_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _simulate_new_bot_stopped_with_unprocessed_updates(
        self,
        *,
        bot_id: str,
        base_id: int,
    ) -> tuple[_FakeTelegramServerQueue, Path]:
        """Run new DurableUpdateQueue: persist 3 updates, advance Telegram offset, leave 1 done + 1 pending + 1 processing."""
        u1 = _make_update_payload(base_id + 1, 10001, f"{bot_id}_u1", "completed order")
        u2 = _make_update_payload(base_id + 2, 10002, f"{bot_id}_u2", "failed retry msg")
        u3 = _make_update_payload(base_id + 3, 10003, f"{bot_id}_u3", "inflight crash msg")
        server = _FakeTelegramServerQueue([u1, u2, u3])

        data_root = self.tmp / "new_data"
        inbox_path = data_root / bot_id / "durable_inbox.sqlite3"
        q = NewDurableUpdateQueue(
            bot_id=bot_id,
            db_path=inbox_path,
            lease_seconds=300,
            update_deserializer=lambda p, _b: p,
        )

        # Poll #1: fetch [u1, u2, u3], persist to SQLite inbox, advance next_offset = base_id + 4
        batch = server.get_updates(offset=q._get_offset_sync())
        q._persist_batch_sync([_WrappedUpdate(x) for x in batch])
        self.assertEqual(q._get_offset_sync(), base_id + 4)

        # Poll #2: new poller calls getUpdates(offset=base_id+4) -> Telegram server PERMANENTLY deletes u1, u2, u3!
        batch2 = server.get_updates(offset=q._get_offset_sync())
        self.assertEqual(batch2, [])
        self.assertEqual(server.remaining_ids(), [])

        # Worker processes u1 -> done; u2 -> fails & re-queued pending; u3 -> claimed processing & stopped abruptly
        c1 = q._claim_one_sync()
        assert c1 is not None and c1["update_id"] == base_id + 1
        q._mark_done_sync(c1["update_id"])

        c2 = q._claim_one_sync()
        assert c2 is not None and c2["update_id"] == base_id + 2
        q._mark_retry_sync(c2["update_id"], c2["attempts"], "Simulated Telegram Timeout", delay=60)

        c3 = q._claim_one_sync()
        assert c3 is not None and c3["update_id"] == base_id + 3
        # Simulate abrupt stop while u3 is still status='processing'
        q.close()

        return server, data_root

    def test_bot1_independent_rollback_incompatibility_and_recovery_export(self) -> None:
        """Bot1 (legacy run_polling): CANNOT read durable_inbox -> naive rollback loses pending & processing updates."""
        server, data_root = self._simulate_new_bot_stopped_with_unprocessed_updates(
            bot_id="bot1", base_id=100
        )

        # 1. Queue rollback safety gate MUST detect pending=1, processing=1, next_offset=104 and BLOCK program rollback
        audit = inspect_queue_rollback_safety(bot_id="bot1", new_data_root=data_root)
        self.assertFalse(audit.safe_for_program_rollback)
        self.assertEqual(audit.pending_count, 1)
        self.assertEqual(audit.processing_count, 1)
        self.assertEqual(audit.done_count, 1)
        self.assertEqual(audit.next_offset, 104)
        self.assertTrue(audit.offset_advanced)

        with self.assertRaises(RuntimeError):
            rollback_bot_migration(bot_id="bot1", target_data_root=data_root)

        # 2. Prove Legacy Bot1 (PTB run_polling, no durable_inbox.sqlite3) gets ZERO updates from Telegram server
        legacy_bot1_received = server.get_updates(offset=None)
        self.assertEqual(legacy_bot1_received, [])  # 102 & 103 are GONE from Telegram server!

        # 3. Safe recovery export extracts BOTH unprocessed updates (102 pending + 103 processing)
        exp = export_unprocessed_updates(
            bot_id="bot1",
            new_data_root=data_root,
            export_dir=self.tmp / "recovery_bot1",
        )
        self.assertEqual(exp.total_unprocessed, 2)
        self.assertEqual(exp.pending_count, 1)
        self.assertEqual(exp.processing_count, 1)
        self.assertEqual([item["update_id"] for item in exp.items], [102, 103])
        self.assertEqual(exp.items[0]["summary"]["text_or_caption"], "failed retry msg")
        self.assertEqual(exp.items[1]["summary"]["text_or_caption"], "inflight crash msg")
        self.assertTrue(Path(exp.export_file).exists())

    def test_bot3_independent_rollback_incompatibility_and_recovery_export(self) -> None:
        """Bot3 (legacy run_polling, independent instance): tested separately from Bot1 & Bot2."""
        server, data_root = self._simulate_new_bot_stopped_with_unprocessed_updates(
            bot_id="bot3", base_id=300
        )

        audit = inspect_queue_rollback_safety(bot_id="bot3", new_data_root=data_root)
        self.assertFalse(audit.safe_for_program_rollback)
        self.assertEqual(audit.pending_count, 1)
        self.assertEqual(audit.processing_count, 1)
        self.assertEqual(audit.done_count, 1)
        self.assertEqual(audit.next_offset, 304)

        with self.assertRaises(RuntimeError):
            rollback_bot_migration(bot_id="bot3", target_data_root=data_root)

        # Legacy Bot3 (run_polling) cannot consume data/bot3/durable_inbox.sqlite3 and Telegram returns []
        self.assertEqual(server.get_updates(offset=None), [])

        exp = export_unprocessed_updates(
            bot_id="bot3",
            new_data_root=data_root,
            export_dir=self.tmp / "recovery_bot3",
        )
        self.assertEqual(exp.total_unprocessed, 2)
        self.assertEqual([item["update_id"] for item in exp.items], [302, 303])
        self.assertEqual(exp.items[0]["summary"]["username"], "bot3_u2")
        self.assertEqual(exp.items[1]["summary"]["username"], "bot3_u3")

    def test_bot2_independent_controlled_rollback_into_real_legacy_durable_queue(self) -> None:
        """Bot2 (legacy durable_queue.py): naive rollback loses data, but controlled inbox export IS consumable by legacy Bot2."""
        server, data_root = self._simulate_new_bot_stopped_with_unprocessed_updates(
            bot_id="bot2", base_id=200
        )

        # 1. Naive program rollback without exporting durable_inbox is blocked
        audit = inspect_queue_rollback_safety(bot_id="bot2", new_data_root=data_root)
        self.assertFalse(audit.safe_for_program_rollback)
        self.assertEqual(server.get_updates(offset=None), [])  # Telegram server already acked 201..203

        # 2. Controlled maintenance-window rollback export folds durable_inbox.sqlite3 + writes unprocessed_updates.json
        rb_export = export_new_data_for_controlled_rollback(
            bot_id="bot2",
            new_data_root=data_root,
            export_root=self.tmp / "rb_bot2",
        )
        self.assertEqual(rb_export.inbox_pending_count, 1)
        self.assertEqual(rb_export.inbox_processing_count, 1)
        self.assertEqual(rb_export.inbox_done_count, 1)
        self.assertEqual(rb_export.inbox_next_offset, 204)
        self.assertIsNotNone(rb_export.unprocessed_export_file)
        self.assertTrue(Path(rb_export.unprocessed_export_file).exists())

        # 3. Verify exported durable_inbox.sqlite3 matches legacy Bot2 SQL contract
        exported_inbox = Path(rb_export.export_dir) / "durable_inbox.sqlite3"
        conn = sqlite3.connect(str(exported_inbox))
        try:
            past = time.time() - 10
            conn.execute("UPDATE inbox SET next_retry_at = ?, lease_until = ? WHERE status != 'done'", (past, past))
            conn.commit()
        finally:
            conn.close()

        legacy_reader = _LegacyBot2QueueSQLReader(str(exported_inbox))
        # Legacy Bot2 reads next_offset=204, SKIPS 201 (done -> zero duplicate!), and claims 202 & 203!
        self.assertEqual(legacy_reader.get_offset(), 204)
        self.assertEqual(legacy_reader.claim_and_complete_all_ready(), [202, 203])

    def test_program_rollback_allowed_only_when_inbox_clean_and_offset_unadvanced(self) -> None:
        data_root = self.tmp / "clean_data"
        inbox_path = data_root / "bot1" / "durable_inbox.sqlite3"
        q = NewDurableUpdateQueue(bot_id="bot1", db_path=inbox_path, update_deserializer=lambda p, _b: p)
        q.close()

        # No updates fetched, next_offset is None -> safe for program rollback
        audit = inspect_queue_rollback_safety(bot_id="bot1", new_data_root=data_root)
        self.assertTrue(audit.safe_for_program_rollback)
        self.assertEqual(audit.blocking_reasons, [])

        removed = rollback_bot_migration(bot_id="bot1", target_data_root=data_root)
        self.assertFalse(removed.exists())


if __name__ == "__main__":
    unittest.main()
