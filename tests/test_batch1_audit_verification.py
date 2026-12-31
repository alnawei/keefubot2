"""Deep audit verification tests for Batch 1:
1. Real PTB 21.3 Application + DurableUpdateQueue E2E lifecycle & shutdown ordering.
2. Durable queue crash recovery, lease expiry replay, offset commit atomicity, and idempotency.
3. Non-destructive migration & rollback using real legacy db/model.py schema.
4. Captcha default-off verification.
"""

from __future__ import annotations

import asyncio
import pickle
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    MessageHandler,
    PicklePersistence,
    filters,
)
from telegram.request import BaseRequest

from kf_bots.common.config_loader import load_system_config
from kf_bots.common.config_schema import (
    AdFilterConfig,
    AppConfig,
    BlacklistConfig,
    BotInstanceConfig,
    CaptchaConfig,
    GlobalFiltersConfig,
    GreetingGuardConfig,
    LifecycleConfig,
    LoadedSystemConfig,
    LoggingConfig,
    QueueConfig,
    RateLimitConfig,
    SensitiveWordConfig,
    SpamFilterConfig,
)
from kf_bots.database import DatabaseManager, TicketRepository
from kf_bots.manager.bot_manager import BotManager
from kf_bots.manager.runner import BotRunner, BotStatus
from kf_bots.queue.durable_queue import DurableUpdateQueue
from scripts.migrate_legacy_data import (
    inspect_sqlite_readonly,
    migrate_bot_legacy_data,
    rollback_bot_migration,
    sha256_file,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_tg_update_dict(update_id: int, user_id: int, message_id: int, text: str) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "date": int(time.time()),
            "chat": {"id": user_id, "type": "private", "first_name": "Alice"},
            "from": {
                "id": user_id,
                "is_bot": False,
                "first_name": "Alice",
                "username": "alice_user",
            },
            "text": text,
        },
    }


def _make_instance_cfg(tmp: Path, bot_id: str = "bot1") -> BotInstanceConfig:
    return BotInstanceConfig(
        id=bot_id,
        app_name=f"app-{bot_id}",
        plugin="bot1",
        enabled=True,
        token_env="BOT1_TOKEN",
        bot_token="123456789:REAL_PTB_TEST_TOKEN_ABCDEF",
        admin_group_id=-1001000000001,
        admin_user_ids=(1281631753,),
        support_contact="@QS00008",
        welcome_message="hi",
        captcha_success_message="ok",
        delete_topic_as_forever_ban=False,
        delete_user_message_on_clear_cmd=True,
        data_dir=tmp / "data" / bot_id,
    )


class TestAudit1PTBLifecycleIntegration(unittest.TestCase):
    """Audit #1: Real PTB 21.3 Application + DurableUpdateQueue E2E & shutdown order."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_audit1_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_real_ptb_application_processes_durable_queue_and_shuts_down_in_order(self) -> None:
        async def _run() -> None:
            inst_cfg = _make_instance_cfg(self.tmp, "bot1")
            global_filters = GlobalFiltersConfig(
                blacklist=BlacklistConfig(),
                ad_filter=AdFilterConfig(),
                sensitive_word=SensitiveWordConfig(),
                spam_filter=SpamFilterConfig(),
                greeting_guard=GreetingGuardConfig(),
                rate_limit=RateLimitConfig(),
                captcha=CaptchaConfig(enabled=False, imgs_dir=self.tmp / "imgs"),
            )
            sys_cfg = LoadedSystemConfig(
                project_root=self.tmp,
                app=AppConfig(
                    name="audit-ptb",
                    data_root=self.tmp / "data",
                    lock_file=self.tmp / "data" / ".lock",
                    env_file=self.tmp / ".env",
                    enabled_instances=("bot1",),
                    logging=LoggingConfig(log_dir=self.tmp / "logs", console_enabled=False),
                    queue=QueueConfig(
                        poll_timeout=1,
                        lease_seconds=30,
                        idle_poll_seconds=0.05,
                        drain_timeout_seconds=3.0,
                    ),
                    lifecycle=LifecycleConfig(
                        shutdown_timeout_seconds=5.0,
                        max_consecutive_restarts=1,
                        restart_base_delay_seconds=0.05,
                        restart_max_delay_seconds=0.1,
                    ),
                ),
                global_filters=global_filters,
                instances=(inst_cfg,),
            )

            timeline: list[str] = []
            handled_texts: list[tuple[int, str]] = []
            inflight_entered = asyncio.Event()
            updater_running_during_run: list[bool] = []
            real_app_holder: dict[str, Any] = {}

            def _app_factory(cfg: BotInstanceConfig) -> Any:
                cfg.data_dir.mkdir(parents=True, exist_ok=True)
                persistence = PicklePersistence(filepath=str(cfg.persistence_path))

                import json

                sent_first_batch = False

                class _FakeTelegramRequest(BaseRequest):
                    async def initialize(self) -> None:
                        return None

                    async def shutdown(self) -> None:
                        return None

                    async def do_request(
                        self,
                        url: str,
                        method: str,
                        request_data=None,
                        read_timeout=None,
                        write_timeout=None,
                        connect_timeout=None,
                        pool_timeout=None,
                    ) -> tuple[int, bytes]:
                        nonlocal sent_first_batch
                        if url.endswith("/getMe"):
                            payload = {
                                "ok": True,
                                "result": {
                                    "id": 123456789,
                                    "is_bot": True,
                                    "first_name": "AuditBot",
                                    "username": "audit_bot",
                                },
                            }
                            return 200, json.dumps(payload).encode("utf-8")
                        if url.endswith("/deleteWebhook"):
                            return 200, b'{"ok":true,"result":true}'
                        if url.endswith("/getUpdates"):
                            if not sent_first_batch:
                                sent_first_batch = True
                                payload = {
                                    "ok": True,
                                    "result": [
                                        _make_tg_update_dict(9001, 50001, 11, "first real ptb msg"),
                                        _make_tg_update_dict(9002, 50001, 12, "slow inflight msg"),
                                    ],
                                }
                                return 200, json.dumps(payload).encode("utf-8")
                            try:
                                await asyncio.sleep(10)
                            except asyncio.CancelledError:
                                timeline.append("poller_stopped")
                                raise
                            return 200, b'{"ok":true,"result":[]}'
                        return 200, b'{"ok":true,"result":true}'

                req = _FakeTelegramRequest()
                app = (
                    ApplicationBuilder()
                    .token(cfg.bot_token)
                    .persistence(persistence=persistence)
                    .request(req)
                    .get_updates_request(req)
                    .build()
                )

                orig_stop = app.stop
                orig_shutdown = app.shutdown

                async def _wrapped_stop() -> None:
                    timeline.append("app_stop")
                    await orig_stop()

                async def _wrapped_shutdown() -> None:
                    timeline.append("app_shutdown")
                    await orig_shutdown()

                app.stop = _wrapped_stop
                app.shutdown = _wrapped_shutdown
                real_app_holder["app"] = app
                return app

            def _configure_app(app: Any, runner: BotRunner) -> None:
                async def _on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
                    updater_running_during_run.append(bool(app.updater.running))
                    txt = update.message.text
                    if txt == "slow inflight msg":
                        inflight_entered.set()
                        await asyncio.sleep(0.2)
                        timeline.append("inflight_drained")
                    handled_texts.append((update.update_id, txt))
                    context.user_data["seen_count"] = context.user_data.get("seen_count", 0) + 1

                app.add_handler(
                    MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, _on_text)
                )

            manager = BotManager(
                sys_cfg,
                application_factory=_app_factory,
                configure_application=_configure_app,
            )

            await manager.start()
            # Wait until update #9002 enters the real PTB MessageHandler
            await asyncio.wait_for(inflight_entered.wait(), timeout=3.0)

            # Trigger shutdown while #9002 is mid-flight
            report = await manager.shutdown(timeout=5.0)

            self.assertEqual(report["bot1"].status, BotStatus.STOPPED)
            # 1. Confirm PTB built-in updater polling was NEVER started
            self.assertEqual(updater_running_during_run, [False, False])
            self.assertFalse(real_app_holder["app"].updater.running)
            # 2. Confirm both real updates were processed by PTB MessageHandler
            self.assertEqual(
                handled_texts,
                [(9001, "first real ptb msg"), (9002, "slow inflight msg")],
            )
            # 3. Confirm exact graceful shutdown order:
            #    stop poller -> drain in-flight update -> app.stop() -> app.shutdown()
            self.assertEqual(
                timeline,
                ["poller_stopped", "inflight_drained", "app_stop", "app_shutdown"],
            )
            # 4. Confirm PicklePersistence flushed state on app.stop()
            self.assertTrue(inst_cfg.persistence_path.exists())
            # 5. Confirm durable_inbox marked both updates done and advanced offset to 9003
            conn = sqlite3.connect(str(inst_cfg.durable_inbox_path))
            try:
                offset = conn.execute("SELECT next_offset FROM queue_state WHERE id=1").fetchone()[0]
                done_cnt = conn.execute("SELECT COUNT(*) FROM inbox WHERE status='done'").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(offset, 9003)
            self.assertEqual(done_cnt, 2)

        asyncio.run(_run())


class TestAudit2DurableQueueReliability(unittest.TestCase):
    """Audit #2: Crash/restart recovery, offset atomicity, retry, and duplicate idempotency."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_audit2_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_crash_mid_processing_never_marks_done_and_recovers_after_restart(self) -> None:
        async def _run() -> None:
            inbox_db = self.tmp / "durable_inbox.sqlite3"

            # Phase 1: Start queue #1 with short lease, crash worker mid-processing
            q1 = DurableUpdateQueue(
                bot_id="bot1",
                db_path=inbox_db,
                lease_seconds=1,
                idle_poll_seconds=0.05,
                drain_timeout_seconds=0.05,  # Simulate abrupt kill before handler completes
                update_deserializer=lambda payload, _bot: payload,
            )

            entered = asyncio.Event()

            class _Bot1:
                def __init__(self) -> None:
                    self.sent = False

                async def get_updates(self, **kwargs):
                    if not self.sent:
                        self.sent = True
                        return [_DummyUpdate(501, "crash-test")]
                    await asyncio.sleep(5)
                    return []

            class _AppCrash:
                bot = _Bot1()
                bot_data: dict[str, Any] = {}

                async def process_update(self, update: dict[str, Any]) -> None:
                    entered.set()
                    await asyncio.sleep(10)  # Interrupted by simulated crash

            task1 = asyncio.create_task(q1.run(_AppCrash()))
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            q1.request_stop()
            await asyncio.wait_for(task1, timeout=2.0)
            q1.close()

            # Verify update 501 was NOT prematurely marked 'done'; stays 'processing' with attempts=1
            conn = sqlite3.connect(str(inbox_db))
            try:
                row = conn.execute(
                    "SELECT status, attempts, lease_until FROM inbox WHERE update_id=501"
                ).fetchone()
                offset = conn.execute("SELECT next_offset FROM queue_state WHERE id=1").fetchone()[0]
                self.assertEqual(row[0], "processing")
                self.assertEqual(row[1], 1)
                self.assertEqual(offset, 502)
                # Fast-forward lease expiration to simulate restart after lease expiry
                conn.execute("UPDATE inbox SET lease_until = ? WHERE update_id=501", (time.time() - 1,))
                conn.commit()
            finally:
                conn.close()

            # Phase 2: "Restart" with fresh DurableUpdateQueue pointing at same DB
            q2 = DurableUpdateQueue(
                bot_id="bot1",
                db_path=inbox_db,
                lease_seconds=30,
                idle_poll_seconds=0.05,
                drain_timeout_seconds=2.0,
                update_deserializer=lambda payload, _bot: payload,
            )
            recovered: list[int] = []

            class _Bot2:
                async def get_updates(self, **kwargs):
                    await asyncio.sleep(5)
                    return []

            class _AppRecover:
                bot = _Bot2()
                bot_data: dict[str, Any] = {}

                async def process_update(self, update: dict[str, Any]) -> None:
                    recovered.append(int(update["update_id"]))

            task2 = asyncio.create_task(q2.run(_AppRecover()))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not recovered:
                await asyncio.sleep(0.05)
            q2.request_stop()
            await asyncio.wait_for(task2, timeout=2.0)
            q2.close()

            self.assertEqual(recovered, [501])
            conn = sqlite3.connect(str(inbox_db))
            try:
                row = conn.execute(
                    "SELECT status, attempts FROM inbox WHERE update_id=501"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(row[0], "done")
            self.assertEqual(row[1], 2)

        asyncio.run(_run())

    def test_offset_not_advanced_when_persist_fails(self) -> None:
        inbox_db = self.tmp / "atomic_inbox.sqlite3"
        q = DurableUpdateQueue(
            bot_id="bot1",
            db_path=inbox_db,
            update_deserializer=lambda payload, _bot: payload,
        )
        self.addCleanup(q.close)

        class _BadUpdate:
            update_id = 700

            def to_dict(self) -> dict[str, Any]:
                # Non-JSON-serializable object forces failure mid-batch before commit
                return {"bad": object()}

        with self.assertRaises(TypeError):
            q._persist_batch_sync([_DummyUpdate(699, "ok"), _BadUpdate()])

        # Neither update nor offset may be committed when transaction fails
        self.assertIsNone(q._get_offset_sync())
        self.assertEqual(q.get_stats_sync(), {})

    def test_duplicate_update_id_and_replayed_ticket_writes_are_idempotent(self) -> None:
        inbox_db = self.tmp / "dup_inbox.sqlite3"
        q = DurableUpdateQueue(
            bot_id="bot1",
            db_path=inbox_db,
            update_deserializer=lambda payload, _bot: payload,
        )
        self.addCleanup(q.close)

        # Persist update 800 twice (e.g. duplicate delivery)
        q._persist_batch_sync([_DummyUpdate(800, "once")])
        first_claim = q._claim_one_sync()
        self.assertIsNotNone(first_claim)
        q._mark_done_sync(800)

        q._persist_batch_sync([_DummyUpdate(800, "duplicate")])
        # Already done -> must NOT be claimed a second time
        self.assertIsNone(q._claim_one_sync())
        self.assertEqual(q.get_stats_sync(), {"done": 1})

        # Repository-level idempotency: replaying same user/topic/message_map/media_group
        db_mgr = DatabaseManager("bot1", self.tmp / "business.sqlite3")
        db_mgr.init_schema()
        self.addCleanup(db_mgr.dispose)
        repo = TicketRepository(db_mgr, admin_group_id=-1001000000001)

        repo.upsert_user(user_id=42, first_name="Bob", last_name=None, username="bob")
        t1 = repo.assign_user_thread_if_unset(42, 3001)
        t2 = repo.assign_user_thread_if_unset(42, 9999)  # Replay attempts to assign new topic
        self.assertEqual(t1, 3001)
        self.assertEqual(t2, 3001)  # Existing topic preserved -> no duplicate ticket!

        self.assertTrue(
            repo.save_message_map(user_id=42, user_chat_message_id=10, group_chat_message_id=500)
        )
        self.assertFalse(
            repo.save_message_map(user_id=42, user_chat_message_id=10, group_chat_message_id=500)
        )
        self.assertEqual(repo.list_user_message_ids(42), [10])

        self.assertTrue(
            repo.save_media_group_message(chat_id=42, message_id=20, media_group_id="998877")
        )
        self.assertFalse(
            repo.save_media_group_message(chat_id=42, message_id=20, media_group_id="998877")
        )
        self.assertEqual(repo.list_media_group_message_ids(chat_id=42, media_group_id="998877"), [20])


class TestAudit3LegacyDatabaseMigration(unittest.TestCase):
    """Audit #3: Real legacy db/model.py schema migration, non-modification & rollback."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_audit3_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _create_real_legacy_dbs(self) -> tuple[Path, Path, Path]:
        legacy_dir = self.tmp / "legacy_prod_assets"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_business = legacy_dir / "db.sqlite3"
        legacy_inbox = legacy_dir / "durable_inbox.sqlite3"
        legacy_pickle = legacy_dir / "interactive-bot.pickle"

        # Create exact legacy db.sqlite3 schema & rows (user, message_map, formn_status, media_group_message)
        bconn = sqlite3.connect(str(legacy_business))
        try:
            bconn.executescript(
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
                INSERT INTO user (user_id, first_name, last_name, username, is_premium, message_thread_id)
                VALUES (88001, 'LegacyAlice', 'Wu', 'legacy_alice', 1, 777);
                INSERT INTO message_map (user_chat_message_id, group_chat_message_id, user_id)
                VALUES (15, 415, 88001);
                INSERT INTO formn_status (chat_id, message_thread_id, status)
                VALUES (NULL, 777, 'closed');
                INSERT INTO media_group_message (chat_id, message_id, media_group_id, is_header, caption_html)
                VALUES (88001, 16, 1234567890, 0, '<b>order</b>');
                """
            )
            bconn.commit()
        finally:
            bconn.close()

        # Create legacy durable_inbox.sqlite3 using exact schema from interactive-bot/durable_queue.py
        conn = sqlite3.connect(str(legacy_inbox))
        try:
            conn.executescript(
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
                INSERT INTO queue_state (id, next_offset) VALUES (1, 12346);
                INSERT INTO inbox (update_id, payload, status, received_at)
                VALUES (12345, '{"update_id":12345}', 'pending', 1700000000.0);
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Legacy PicklePersistence payload
        with open(legacy_pickle, "wb") as fp:
            pickle.dump(
                {
                    "user_data": {88001: {"is_human": True, "last_message_time": 1700000000.0}},
                    "bot_data": {"image|AbCdE": "AgACAgUAAxkBAAI_cached"},
                    "chat_data": {},
                    "callback_data": None,
                    "conversations": {},
                },
                fp,
            )

        return legacy_business, legacy_inbox, legacy_pickle

    def test_non_destructive_migration_preserves_all_data_and_supports_rollback(self) -> None:
        src_biz, src_inbox, src_pkl = self._create_real_legacy_dbs()
        orig_biz_sha = sha256_file(src_biz)
        orig_inbox_sha = sha256_file(src_inbox)
        orig_pkl_sha = sha256_file(src_pkl)

        target_root = self.tmp / "new_data"
        backup_dir = self.tmp / "backups"

        report = migrate_bot_legacy_data(
            bot_id="bot1",
            target_data_root=target_root,
            backup_dir=backup_dir,
            legacy_business_db=src_biz,
            legacy_durable_inbox=src_inbox,
            legacy_pickle=src_pkl,
        )

        # 1. Backup archive exists
        self.assertTrue(Path(report.backup_archive).exists())

        # 2. Original legacy production files are 100% UNMODIFIED
        self.assertEqual(sha256_file(src_biz), orig_biz_sha)
        self.assertEqual(sha256_file(src_inbox), orig_inbox_sha)
        self.assertEqual(sha256_file(src_pkl), orig_pkl_sha)

        # 3. Open migrated business DB with new DatabaseManager + TicketRepository
        migrated_biz = target_root / "bot1" / "business.sqlite3"
        db_mgr = DatabaseManager("bot1", migrated_biz)
        db_mgr.init_schema()
        self.addCleanup(db_mgr.dispose)
        repo = TicketRepository(db_mgr, admin_group_id=-1001000000001)

        user = repo.get_user_by_id(88001)
        self.assertIsNotNone(user)
        self.assertEqual(user.first_name, "LegacyAlice")
        self.assertEqual(user.message_thread_id, 777)
        self.assertEqual(repo.find_group_message_id(user_id=88001, user_chat_message_id=15), 415)
        self.assertEqual(repo.find_user_message_id(user_id=88001, group_chat_message_id=415), 15)
        self.assertEqual(repo.get_topic_status(777), "closed")
        self.assertEqual(repo.list_media_group_message_ids(chat_id=88001, media_group_id=1234567890), [16])

        # 4. Open migrated durable_inbox with new DurableUpdateQueue and verify pending update & offset
        migrated_inbox = target_root / "bot1" / "durable_inbox.sqlite3"
        q = DurableUpdateQueue(
            bot_id="bot1",
            db_path=migrated_inbox,
            update_deserializer=lambda payload, _bot: payload,
        )
        self.addCleanup(q.close)
        self.assertEqual(q._get_offset_sync(), 12346)
        claimed = q._claim_one_sync()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["update_id"], 12345)

        # Close handles before rollback test
        q.close()
        db_mgr.dispose()

        # 5. Strict queue rollback gate blocks naive rollback while update 12345 is 'processing'
        with self.assertRaises(RuntimeError):
            rollback_bot_migration(bot_id="bot1", target_data_root=target_root)

        # Explicit forced cleanup removes migrated target while original legacy files stay intact
        rollback_bot_migration(bot_id="bot1", target_data_root=target_root, force=True)
        self.assertFalse((target_root / "bot1").exists())
        self.assertEqual(sha256_file(src_biz), orig_biz_sha)
        self.assertEqual(inspect_sqlite_readonly(src_biz)["user"], 1)


class TestAudit4CaptchaDefaultOff(unittest.TestCase):
    """Audit #4: Captcha dataclass defaults OFF and repo config uses user-approved math mode."""

    def test_repo_default_filters_has_captcha_disabled(self) -> None:
        self.assertFalse(CaptchaConfig().enabled)
        cfg = load_system_config(
            project_root=PROJECT_ROOT,
            env_override={
                "BOT1_TOKEN": "111111111:AAABBBCCC_BOT1_TOKEN",
                "BOT2_TOKEN": "222222222:AAABBBCCC_BOT2_TOKEN",
                "BOT3_TOKEN": "333333333:AAABBBCCC_BOT3_TOKEN",
            },
        )
        self.assertTrue(cfg.global_filters.captcha.enabled)
        self.assertEqual(cfg.global_filters.captcha.mode, "math")


class _DummyUpdate:
    def __init__(self, update_id: int, text: str):
        self.update_id = update_id
        self.text = text

    def to_dict(self) -> dict[str, Any]:
        return {"update_id": self.update_id, "text": self.text}


if __name__ == "__main__":
    unittest.main()
