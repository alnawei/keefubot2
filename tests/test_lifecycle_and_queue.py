"""Tests for non-blocking DurableUpdateQueue and fault-isolated BotManager lifecycle."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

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
from kf_bots.manager.bot_manager import BotManager
from kf_bots.manager.runner import BotStatus
from kf_bots.queue.durable_queue import DurableUpdateQueue


class InvalidToken(Exception):
    """Test double matching PTB InvalidToken error class name."""


class FakeUpdate:
    def __init__(self, update_id: int, text: str = "hi"):
        self.update_id = update_id
        self.text = text

    def to_dict(self) -> dict[str, Any]:
        return {"update_id": self.update_id, "text": self.text}


class FakeBot:
    def __init__(self, queued_batches: list[list[FakeUpdate]], *, poll_error: Exception | None = None):
        self._batches = list(queued_batches)
        self._poll_error = poll_error
        self.deleted_webhook = False
        self.poll_calls = 0

    async def delete_webhook(self, drop_pending_updates: bool = False) -> None:
        assert drop_pending_updates is False
        self.deleted_webhook = True

    async def get_updates(self, **kwargs) -> list[FakeUpdate]:
        self.poll_calls += 1
        if self._poll_error is not None:
            raise self._poll_error
        if self._batches:
            return self._batches.pop(0)
        await asyncio.sleep(0.05)
        return []


class FakeApplication:
    def __init__(
        self,
        bot: FakeBot,
        *,
        on_process: Any = None,
        init_error: Exception | None = None,
    ):
        self.bot = bot
        self.bot_data: dict[str, Any] = {}
        self.running = False
        self.events: list[str] = []
        self.processed: list[int] = []
        self._on_process = on_process
        self._init_error = init_error

    async def initialize(self) -> None:
        self.events.append("initialize")
        if self._init_error is not None:
            raise self._init_error

    async def start(self) -> None:
        self.events.append("start")
        self.running = True

    async def stop(self) -> None:
        self.events.append("stop")
        self.running = False

    async def shutdown(self) -> None:
        self.events.append("shutdown")

    async def process_update(self, update: dict[str, Any]) -> None:
        uid = int(update["update_id"])
        if self._on_process is not None:
            await self._on_process(update, self)
        self.processed.append(uid)


class FakeDBManager:
    def __init__(self) -> None:
        self.initialized = False
        self.disposed = False

    def init_schema(self) -> None:
        self.initialized = True

    def dispose(self) -> None:
        self.disposed = True


def _make_system_config(tmp: Path) -> LoadedSystemConfig:
    global_filters = GlobalFiltersConfig(
        blacklist=BlacklistConfig(),
        ad_filter=AdFilterConfig(),
        sensitive_word=SensitiveWordConfig(),
        spam_filter=SpamFilterConfig(),
        greeting_guard=GreetingGuardConfig(),
        rate_limit=RateLimitConfig(),
        captcha=CaptchaConfig(imgs_dir=tmp / "imgs"),
    )
    app_cfg = AppConfig(
        name="test-keefufuboot",
        data_root=tmp / "data",
        lock_file=tmp / "data" / ".lock",
        env_file=tmp / ".env",
        enabled_instances=("bot1", "bot2", "bot3"),
        logging=LoggingConfig(log_dir=tmp / "logs", console_enabled=False),
        queue=QueueConfig(
            poll_timeout=1,
            lease_seconds=30,
            idle_poll_seconds=0.05,
            drain_timeout_seconds=3.0,
        ),
        lifecycle=LifecycleConfig(
            shutdown_timeout_seconds=5.0,
            max_consecutive_restarts=2,
            restart_base_delay_seconds=0.05,
            restart_max_delay_seconds=0.1,
        ),
    )
    instances = (
        BotInstanceConfig(
            id="bot1",
            app_name="bot1",
            plugin="bot1",
            enabled=True,
            token_env="BOT1_TOKEN",
            bot_token="111111111:TOKEN_1",
            admin_group_id=-1001000000001,
            admin_user_ids=(1,),
            support_contact="@support",
            welcome_message="hi1",
            captcha_success_message="ok1",
            delete_topic_as_forever_ban=False,
            delete_user_message_on_clear_cmd=True,
            data_dir=tmp / "data" / "bot1",
        ),
        BotInstanceConfig(
            id="bot2",
            app_name="bot2",
            plugin="bot2",
            enabled=True,
            token_env="BOT2_TOKEN",
            bot_token="222222222:TOKEN_2",
            admin_group_id=-1001000000002,
            admin_user_ids=(2,),
            support_contact="@support",
            welcome_message="hi2",
            captcha_success_message="ok2",
            delete_topic_as_forever_ban=False,
            delete_user_message_on_clear_cmd=True,
            data_dir=tmp / "data" / "bot2",
        ),
        BotInstanceConfig(
            id="bot3",
            app_name="bot3",
            plugin="bot1",
            enabled=True,
            token_env="BOT3_TOKEN",
            bot_token="333333333:TOKEN_3",
            admin_group_id=-1001000000003,
            admin_user_ids=(3,),
            support_contact="@support",
            welcome_message="hi3",
            captcha_success_message="ok3",
            delete_topic_as_forever_ban=False,
            delete_user_message_on_clear_cmd=True,
            data_dir=tmp / "data" / "bot3",
        ),
    )
    return LoadedSystemConfig(
        project_root=tmp,
        app=app_cfg,
        global_filters=global_filters,
        instances=instances,
    )


class TestDurableQueueAndBotManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kf_mgr_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_durable_queue_retry_hook_closes_failure_loop(self) -> None:
        async def _run() -> None:
            q = DurableUpdateQueue(
                bot_id="bot1",
                db_path=self.tmp / "inbox.sqlite3",
                idle_poll_seconds=0.05,
                drain_timeout_seconds=2.0,
                update_deserializer=lambda payload, _bot: payload,
            )
            self.addCleanup(q.close)

            attempts_seen: list[int] = []

            async def _on_process(upd: dict[str, Any], _app: FakeApplication) -> None:
                uid = int(upd["update_id"])
                attempts_seen.append(uid)
                if len(attempts_seen) == 1:
                    # Simulate PTB error_handler reporting failure back to DurableUpdateQueue
                    q.mark_update_failed(uid, "Simulated Telegram timeout", retry_after=0.01)

            bot = FakeBot([[FakeUpdate(1001, "hello")]])
            app = FakeApplication(bot, on_process=_on_process)

            task = asyncio.create_task(q.run(app))
            # Wait for first attempt to mark pending for retry
            await asyncio.sleep(0.15)
            stats_after_fail = q.get_stats_sync()
            self.assertEqual(stats_after_fail.get("pending"), 1)
            self.assertEqual(stats_after_fail.get("done", 0), 0)

            # Fast-forward next_retry_at so second attempt runs immediately in test
            conn = sqlite3.connect(str(self.tmp / "inbox.sqlite3"))
            try:
                conn.execute("UPDATE inbox SET next_retry_at = ? WHERE update_id = 1001", (time.time() - 1,))
                conn.commit()
            finally:
                conn.close()

            await asyncio.sleep(0.15)
            q.request_stop()
            await task

            self.assertEqual(attempts_seen, [1001, 1001])
            self.assertEqual(q.get_stats_sync().get("done"), 1)

        asyncio.run(_run())

    def test_durable_queue_drains_inflight_update_on_stop(self) -> None:
        async def _run() -> None:
            q = DurableUpdateQueue(
                bot_id="bot1",
                db_path=self.tmp / "drain.sqlite3",
                idle_poll_seconds=0.05,
                drain_timeout_seconds=2.0,
                update_deserializer=lambda payload, _bot: payload,
            )
            self.addCleanup(q.close)

            started_processing = asyncio.Event()
            finished_processing = asyncio.Event()

            async def _slow_handler(_upd: dict[str, Any], _app: FakeApplication) -> None:
                started_processing.set()
                await asyncio.sleep(0.2)
                finished_processing.set()

            bot = FakeBot([[FakeUpdate(2001, "slow")]])
            app = FakeApplication(bot, on_process=_slow_handler)

            task = asyncio.create_task(q.run(app))
            await asyncio.wait_for(started_processing.wait(), timeout=2.0)

            # Request stop while update 2001 is mid-flight
            q.request_stop()
            await asyncio.wait_for(task, timeout=2.0)

            self.assertTrue(finished_processing.is_set())
            self.assertEqual(q.get_stats_sync().get("done"), 1)

        asyncio.run(_run())

    def test_bot_manager_fault_isolation_and_graceful_shutdown(self) -> None:
        async def _run() -> None:
            sys_cfg = _make_system_config(self.tmp)
            apps: dict[str, FakeApplication] = {}
            dbs: dict[str, FakeDBManager] = {}
            bot3_boot_count = 0

            def _app_factory(inst: BotInstanceConfig) -> FakeApplication:
                nonlocal bot3_boot_count
                if inst.id == "bot1":
                    bot = FakeBot([[FakeUpdate(1, "b1-msg1"), FakeUpdate(2, "b1-msg2")]])
                    app = FakeApplication(bot)
                elif inst.id == "bot2":
                    # Fatal auth failure: bot2 must be isolated without harming bot1 or bot3
                    bot = FakeBot([])
                    app = FakeApplication(bot, init_error=InvalidToken("Bad bot2 token"))
                else:
                    # Transient failure on first boot, succeeds on second boot
                    bot3_boot_count += 1
                    if bot3_boot_count == 1:
                        bot = FakeBot([])
                        app = FakeApplication(bot, init_error=RuntimeError("Transient startup error"))
                    else:
                        bot = FakeBot([[FakeUpdate(301, "b3-msg1")]])
                        app = FakeApplication(bot)
                apps[inst.id] = app
                return app

            def _db_factory(inst: BotInstanceConfig) -> FakeDBManager:
                db = FakeDBManager()
                dbs[inst.id] = db
                return db

            def _queue_factory(inst: BotInstanceConfig, q_cfg: QueueConfig) -> DurableUpdateQueue:
                return DurableUpdateQueue(
                    bot_id=inst.id,
                    db_path=inst.durable_inbox_path,
                    poll_timeout=q_cfg.poll_timeout,
                    lease_seconds=q_cfg.lease_seconds,
                    idle_poll_seconds=q_cfg.idle_poll_seconds,
                    drain_timeout_seconds=q_cfg.drain_timeout_seconds,
                    update_deserializer=lambda payload, _bot: payload,
                )

            manager = BotManager(
                sys_cfg,
                application_factory=_app_factory,
                db_manager_factory=_db_factory,
                queue_factory=_queue_factory,
            )

            await manager.start()

            # Wait until bot1 & bot3 process their updates and bot2 enters FAILED_FATAL
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                report = manager.get_health_report()
                if (
                    report["bot2"].status == BotStatus.FAILED_FATAL
                    and report["bot1"].status == BotStatus.RUNNING
                    and report["bot3"].status == BotStatus.RUNNING
                    and apps["bot1"].processed == [1, 2]
                    and apps["bot3"].processed == [301]
                ):
                    break
                await asyncio.sleep(0.05)

            mid_report = manager.get_health_report()
            self.assertEqual(mid_report["bot2"].status, BotStatus.FAILED_FATAL)
            self.assertEqual(mid_report["bot1"].status, BotStatus.RUNNING)
            self.assertEqual(mid_report["bot3"].status, BotStatus.RUNNING)
            self.assertEqual(apps["bot1"].processed, [1, 2])
            self.assertEqual(apps["bot3"].processed, [301])
            self.assertEqual(bot3_boot_count, 2)

            # Graceful shutdown
            final_report = await manager.shutdown(timeout=3.0)
            self.assertEqual(final_report["bot1"].status, BotStatus.STOPPED)
            self.assertEqual(final_report["bot2"].status, BotStatus.FAILED_FATAL)
            self.assertEqual(final_report["bot3"].status, BotStatus.STOPPED)

            # Exact PTB 21.3 lifecycle sequence for healthy bots
            self.assertEqual(
                apps["bot1"].events,
                ["initialize", "start", "stop", "shutdown"],
            )
            self.assertEqual(
                apps["bot3"].events,
                ["initialize", "start", "stop", "shutdown"],
            )
            self.assertTrue(apps["bot1"].bot.deleted_webhook)
            self.assertTrue(apps["bot3"].bot.deleted_webhook)

            # All DB managers disposed cleanly
            for db in dbs.values():
                self.assertTrue(db.disposed)

            # Zero dangling bot-runner or durable queue tasks
            remaining_names = [
                t.get_name()
                for t in asyncio.all_tasks()
                if t.get_name().startswith(("bot-runner:", "bot1:", "bot2:", "bot3:"))
            ]
            self.assertEqual(remaining_names, [])

        asyncio.run(_run())

    def test_real_ptb_application_factory_creates_isolated_apps(self) -> None:
        from kf_bots.manager.runner import _default_ptb_application_factory

        sys_cfg = _make_system_config(self.tmp)
        app1 = _default_ptb_application_factory(sys_cfg.get_instance("bot1"))
        app3 = _default_ptb_application_factory(sys_cfg.get_instance("bot3"))

        self.assertIsNot(app1, app3)
        self.assertIsNot(app1.bot, app3.bot)
        self.assertIsNot(app1.bot_data, app3.bot_data)
        self.assertIsNot(app1.persistence, app3.persistence)
        self.assertNotEqual(app1.persistence.filepath, app3.persistence.filepath)
        self.assertEqual(app1.bot.token, "111111111:TOKEN_1")
        self.assertEqual(app3.bot.token, "333333333:TOKEN_3")


if __name__ == "__main__":
    unittest.main()
