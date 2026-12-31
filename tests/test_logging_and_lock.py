"""Tests for contextvars bot_id logging isolation and single-process locking."""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import unittest
from pathlib import Path

from kf_bots.common.config_schema import LoggingConfig
from kf_bots.common.logging_setup import set_current_bot_id, setup_logging
from kf_bots.common.process_lock import ProcessLock, ProcessLockError


class TestLoggingAndProcessLock(unittest.TestCase):
    def test_async_bot_id_log_isolation(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kf_log_test_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)

        log_cfg = LoggingConfig(
            level="INFO",
            log_dir=tmp / "logs",
            file_name="test.log",
            backup_days=3,
            console_enabled=False,
        )
        setup_logging(log_cfg)

        # Ensure httpx is silenced to avoid leaking Telegram Bot Tokens
        self.assertEqual(logging.getLogger("httpx").level, logging.ERROR)

        async def _worker(bot_id: str) -> None:
            set_current_bot_id(bot_id)
            logger = logging.getLogger("kf_bots.test")
            for idx in range(5):
                logger.info("event-%s-%d", bot_id, idx)
                await asyncio.sleep(0.01)

        async def _run() -> None:
            await asyncio.gather(
                _worker("bot1"),
                _worker("bot2"),
                _worker("bot3"),
            )

        asyncio.run(_run())

        content = (tmp / "logs" / "test.log").read_text(encoding="utf-8")
        lines = [ln for ln in content.splitlines() if "event-" in ln]
        self.assertEqual(len(lines), 15)

        for bot_id in ("bot1", "bot2", "bot3"):
            for idx in range(5):
                expected_tag = f"[{bot_id}]"
                expected_msg = f"event-{bot_id}-{idx}"
                matched = [ln for ln in lines if expected_msg in ln]
                self.assertEqual(len(matched), 1)
                self.assertIn(expected_tag, matched[0])

    def test_process_lock_blocks_duplicate_acquire(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kf_lock_test_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        lock_file = tmp / ".keefufuboot.lock"

        lock1 = ProcessLock(lock_file)
        lock2 = ProcessLock(lock_file)

        lock1.acquire()
        try:
            with self.assertRaises(ProcessLockError):
                lock2.acquire()
        finally:
            lock1.release()

        # Re-acquiring after release must succeed
        with lock2:
            self.assertTrue(lock_file.exists())


if __name__ == "__main__":
    unittest.main()
