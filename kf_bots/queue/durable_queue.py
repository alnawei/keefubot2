"""Non-blocking durable Telegram update inbox for multi-bot PTB 21.x runtime.

Improvements over legacy interactive-bot/durable_queue.py:
- 100% SQLite table schema compatibility (inbox + queue_state + idx_inbox_ready).
- All SQLite I/O runs via asyncio.to_thread with a guarded reusable connection,
  so one bot's disk fsync or lock wait never blocks sibling bots on the event loop.
- Event-driven worker wakeup replaces 0.5s busy SQLite polling when idle.
- Direct queue.mark_update_failed() API closes the retry loop without polluting
  PicklePersistence bot_data (while keeping legacy _durable_failed_update_ids fallback).
- Explicit error classification for InvalidToken, Conflict, RetryAfter, NetworkError.
- Graceful stop: stops poller first, then drains the currently processing update.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)


class FatalBotError(RuntimeError):
    """Unrecoverable bot-level error (e.g. InvalidToken or persistent 409 Conflict)."""


def _get_telegram_error_classes() -> dict[str, tuple[type[BaseException], ...]]:
    try:
        from telegram.error import Conflict, InvalidToken, RetryAfter  # type: ignore

        return {
            "invalid_token": (InvalidToken,),
            "conflict": (Conflict,),
            "retry_after": (RetryAfter,),
        }
    except ImportError:
        return {
            "invalid_token": (),
            "conflict": (),
            "retry_after": (),
        }


def _default_update_deserializer(payload_dict: dict[str, Any], bot: Any) -> Any:
    from telegram import Update  # type: ignore

    return Update.de_json(payload_dict, bot)


def _get_allowed_updates() -> Any:
    try:
        from telegram import Update  # type: ignore

        return Update.ALL_TYPES
    except ImportError:
        return None


def _is_error_named(exc: BaseException, names: tuple[str, ...]) -> bool:
    cls_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(cls_names.intersection(names))


class DurableUpdateQueue:
    """Per-bot durable SQLite inbox with non-blocking poller and single ordered worker."""

    def __init__(
        self,
        *,
        bot_id: str,
        db_path: str | Path,
        poll_timeout: int = 25,
        lease_seconds: int = 300,
        idle_poll_seconds: float = 2.0,
        drain_timeout_seconds: float = 15.0,
        max_consecutive_conflicts: int = 3,
        conflict_base_backoff_seconds: float = 30.0,
        update_deserializer: Callable[[dict[str, Any], Any], Any] | None = None,
    ):
        self.bot_id = bot_id
        self.db_path = Path(db_path).resolve()
        self.poll_timeout = int(poll_timeout)
        self.lease_seconds = int(lease_seconds)
        self.idle_poll_seconds = float(idle_poll_seconds)
        self.drain_timeout_seconds = float(drain_timeout_seconds)
        self.max_consecutive_conflicts = int(max_consecutive_conflicts)
        self.conflict_base_backoff_seconds = float(conflict_base_backoff_seconds)
        self._deserialize = update_deserializer or _default_update_deserializer

        self._db_lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

        self._stopping: asyncio.Event | None = None
        self._wake_event: asyncio.Event | None = None
        self._poller_task: asyncio.Task[Any] | None = None

        # In-memory failure reports for the currently processed update (avoids Pickle pollution)
        self._failed_updates: dict[int, tuple[str, float | None]] = {}

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db_sync()

    # ==================================================================
    # SQLite Layer (always called under self._db_lock, via asyncio.to_thread)
    # ==================================================================

    def _get_conn_locked(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=FULL")
            self._conn = conn
        return self._conn

    def _init_db_sync(self) -> None:
        with self._db_lock:
            conn = self._get_conn_locked()
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS inbox (
                        update_id INTEGER PRIMARY KEY,
                        payload TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_retry_at REAL NOT NULL DEFAULT 0,
                        lease_until REAL NOT NULL DEFAULT 0,
                        last_error TEXT,
                        received_at REAL NOT NULL,
                        processed_at REAL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS queue_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        next_offset INTEGER
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO queue_state (id, next_offset)
                    VALUES (1, NULL)
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_inbox_ready
                    ON inbox (status, next_retry_at, lease_until)
                    """
                )

    def _get_offset_sync(self) -> int | None:
        with self._db_lock:
            conn = self._get_conn_locked()
            row = conn.execute(
                "SELECT next_offset FROM queue_state WHERE id = 1"
            ).fetchone()
            return row["next_offset"] if row else None

    def _persist_batch_sync(self, updates: list[Any]) -> int:
        if not updates:
            return 0

        now = time.time()
        with self._db_lock:
            conn = self._get_conn_locked()
            conn.execute("BEGIN IMMEDIATE")
            try:
                max_id: int | None = None
                for update in updates:
                    update_id = int(update.update_id)
                    payload_dict = (
                        update.to_dict()
                        if hasattr(update, "to_dict")
                        else dict(update)
                    )
                    payload = json.dumps(
                        payload_dict,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO inbox (update_id, payload, status, received_at)
                        VALUES (?, ?, 'pending', ?)
                        """,
                        (update_id, payload, now),
                    )
                    max_id = update_id if max_id is None else max(max_id, update_id)

                if max_id is not None:
                    # Atomic commit of update payloads and Telegram offset
                    conn.execute(
                        "UPDATE queue_state SET next_offset = ? WHERE id = 1",
                        (max_id + 1,),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        log.debug("Persisted %s Telegram updates.", len(updates))
        return len(updates)

    def _claim_one_sync(self) -> dict[str, Any] | None:
        now = time.time()
        with self._db_lock:
            conn = self._get_conn_locked()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT update_id, payload, attempts
                    FROM inbox
                    WHERE (status = 'pending' AND next_retry_at <= ?)
                       OR (status = 'processing' AND lease_until <= ?)
                    ORDER BY update_id
                    LIMIT 1
                    """,
                    (now, now),
                ).fetchone()

                if row is None:
                    conn.commit()
                    return None

                conn.execute(
                    """
                    UPDATE inbox
                    SET status = 'processing',
                        attempts = attempts + 1,
                        lease_until = ?
                    WHERE update_id = ?
                    """,
                    (now + self.lease_seconds, row["update_id"]),
                )
                conn.commit()
                return {
                    "update_id": int(row["update_id"]),
                    "payload": row["payload"],
                    "attempts": int(row["attempts"]) + 1,
                }
            except Exception:
                conn.rollback()
                raise

    def _mark_done_sync(self, update_id: int) -> None:
        with self._db_lock:
            conn = self._get_conn_locked()
            with conn:
                conn.execute(
                    """
                    UPDATE inbox
                    SET status = 'done',
                        processed_at = ?,
                        lease_until = 0,
                        last_error = NULL
                    WHERE update_id = ?
                    """,
                    (time.time(), update_id),
                )

    def _mark_retry_sync(
        self,
        update_id: int,
        attempts: int,
        error: str,
        delay: float | timedelta | None = None,
    ) -> float:
        backoff = float(min(5 * (2 ** max(0, attempts - 1)), 300))
        if delay is not None:
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            backoff = max(backoff, min(float(delay), 3600.0))

        with self._db_lock:
            conn = self._get_conn_locked()
            with conn:
                conn.execute(
                    """
                    UPDATE inbox
                    SET status = 'pending',
                        next_retry_at = ?,
                        lease_until = 0,
                        last_error = ?
                    WHERE update_id = ?
                    """,
                    (time.time() + backoff, str(error)[:4000], update_id),
                )
        return backoff

    def get_stats_sync(self) -> dict[str, int]:
        """Return inbox counts by status for monitoring and tests."""
        with self._db_lock:
            conn = self._get_conn_locked()
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM inbox GROUP BY status"
            ).fetchall()
            return {row["status"]: int(row["cnt"]) for row in rows}

    def close(self) -> None:
        with self._db_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    # ==================================================================
    # Failure Reporting Hook (for unified error_handler)
    # ==================================================================

    def mark_update_failed(
        self,
        update_id: int,
        error: str,
        retry_after: float | timedelta | None = None,
    ) -> None:
        """Called by error_handler to signal that the current update must be retried."""
        delay_sec: float | None = None
        if isinstance(retry_after, timedelta):
            delay_sec = retry_after.total_seconds()
        elif retry_after is not None:
            delay_sec = float(retry_after)
        self._failed_updates[int(update_id)] = (str(error), delay_sec)

    # ==================================================================
    # Async Loops
    # ==================================================================

    def request_stop(self) -> None:
        """Signal poller to stop fetching and worker to drain gracefully."""
        if self._stopping is not None:
            self._stopping.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._poller_task is not None and not self._poller_task.done():
            self._poller_task.cancel()

    async def _sleep_interruptible(self, seconds: float) -> None:
        assert self._stopping is not None
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _poll_loop(self, application: Any) -> None:
        assert self._stopping is not None and self._wake_event is not None
        bot = application.bot
        err_classes = _get_telegram_error_classes()
        allowed_updates = _get_allowed_updates()

        consecutive_errors = 0
        consecutive_conflicts = 0

        while not self._stopping.is_set():
            try:
                offset = await asyncio.to_thread(self._get_offset_sync)
                updates = await bot.get_updates(
                    offset=offset,
                    timeout=self.poll_timeout,
                    read_timeout=self.poll_timeout + 15,
                    connect_timeout=15,
                    write_timeout=15,
                    pool_timeout=15,
                    allowed_updates=allowed_updates,
                )
                consecutive_errors = 0
                consecutive_conflicts = 0

                if updates:
                    persisted = await asyncio.to_thread(self._persist_batch_sync, list(updates))
                    if persisted > 0:
                        self._wake_event.set()

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if (
                    (err_classes["invalid_token"] and isinstance(exc, err_classes["invalid_token"]))
                    or _is_error_named(exc, ("InvalidToken", "Unauthorized"))
                ):
                    log.error("Fatal Telegram auth error while polling: %s", exc)
                    raise FatalBotError(f"Telegram token invalid or unauthorized: {exc}") from exc

                if (
                    (err_classes["conflict"] and isinstance(exc, err_classes["conflict"]))
                    or _is_error_named(exc, ("Conflict",))
                ):
                    consecutive_conflicts += 1
                    log.error(
                        "Telegram 409 Conflict (%s/%s): another process is polling this token! %s",
                        consecutive_conflicts,
                        self.max_consecutive_conflicts,
                        exc,
                    )
                    if consecutive_conflicts >= self.max_consecutive_conflicts:
                        raise FatalBotError(
                            f"Persistent Telegram 409 Conflict after {consecutive_conflicts} attempts"
                        ) from exc
                    backoff = min(
                        self.conflict_base_backoff_seconds * (2 ** (consecutive_conflicts - 1)),
                        120.0,
                    )
                    await self._sleep_interruptible(backoff)
                    continue

                if (
                    (err_classes["retry_after"] and isinstance(exc, err_classes["retry_after"]))
                    or _is_error_named(exc, ("RetryAfter",))
                ):
                    retry_after = getattr(exc, "retry_after", 5)
                    if isinstance(retry_after, timedelta):
                        retry_after = retry_after.total_seconds()
                    wait_sec = max(1.0, float(retry_after))
                    log.warning("Telegram RetryAfter during polling; sleeping %.1fs", wait_sec)
                    await self._sleep_interruptible(wait_sec)
                    continue

                consecutive_errors += 1
                base = min(2.0 * (2 ** min(consecutive_errors - 1, 4)), 30.0)
                jitter = random.uniform(0.0, 0.5)
                log.exception(
                    "Telegram polling error (#%s); retrying in %.1fs",
                    consecutive_errors,
                    base + jitter,
                )
                await self._sleep_interruptible(base + jitter)

    async def _worker_loop(self, application: Any) -> None:
        assert self._stopping is not None and self._wake_event is not None
        bot = application.bot
        err_classes = _get_telegram_error_classes()

        while not self._stopping.is_set():
            item = await asyncio.to_thread(self._claim_one_sync)
            if item is None:
                self._wake_event.clear()
                if self._stopping.is_set():
                    break
                try:
                    await asyncio.wait_for(
                        self._wake_event.wait(),
                        timeout=self.idle_poll_seconds,
                    )
                except asyncio.TimeoutError:
                    pass
                continue

            update_id = item["update_id"]
            self._failed_updates.pop(update_id, None)
            legacy_failed_ids = getattr(application, "bot_data", {}).get(
                "_durable_failed_update_ids"
            )
            if isinstance(legacy_failed_ids, set):
                legacy_failed_ids.discard(update_id)

            try:
                update = self._deserialize(json.loads(item["payload"]), bot)
                await application.process_update(update)

                # Check direct queue failure hook first, then legacy bot_data set fallback
                reported = self._failed_updates.pop(update_id, None)
                legacy_hit = (
                    isinstance(legacy_failed_ids, set) and update_id in legacy_failed_ids
                )
                if legacy_hit:
                    legacy_failed_ids.discard(update_id)

                if reported is not None:
                    err_msg, retry_after = reported
                    backoff = await asyncio.to_thread(
                        self._mark_retry_sync,
                        update_id,
                        item["attempts"],
                        err_msg,
                        retry_after,
                    )
                    is_transient = any(
                        tok in err_msg for tok in ("TimedOut", "NetworkError", "RetryAfter")
                    )
                    if is_transient and int(item["attempts"]) <= 2:
                        log.warning(
                            "Update %s transient failure (attempt #%s). Retry in %.1fs. Error: %s",
                            update_id,
                            item["attempts"],
                            backoff,
                            err_msg,
                        )
                    else:
                        log.error(
                            "Update %s failed via error_handler (attempt #%s). Retry in %.1fs. Error: %s",
                            update_id,
                            item["attempts"],
                            backoff,
                            err_msg,
                        )
                elif legacy_hit:
                    backoff = await asyncio.to_thread(
                        self._mark_retry_sync,
                        update_id,
                        item["attempts"],
                        "Handler raised an exception.",
                        None,
                    )
                    log.error(
                        "Update %s failed (legacy flag). Retry in %.1fs.",
                        update_id,
                        backoff,
                    )
                else:
                    await asyncio.to_thread(self._mark_done_sync, update_id)

            except asyncio.CancelledError:
                # Leave status='processing'; lease expiry guarantees safe replay on restart
                raise
            except Exception as exc:
                retry_after = None
                if (
                    (err_classes["retry_after"] and isinstance(exc, err_classes["retry_after"]))
                    or _is_error_named(exc, ("RetryAfter",))
                ):
                    retry_after = getattr(exc, "retry_after", None)

                backoff = await asyncio.to_thread(
                    self._mark_retry_sync,
                    update_id,
                    item["attempts"],
                    repr(exc),
                    retry_after,
                )
                log.error(
                    "Update %s raised unhandled exception. Retry in %.1fs. Error: %r",
                    update_id,
                    backoff,
                    exc,
                )

    async def run(self, application: Any) -> None:
        """Run poller and worker concurrently with graceful draining on stop."""
        self._stopping = asyncio.Event()
        self._wake_event = asyncio.Event()

        poller = asyncio.create_task(
            self._poll_loop(application),
            name=f"{self.bot_id}:durable-poller",
        )
        worker = asyncio.create_task(
            self._worker_loop(application),
            name=f"{self.bot_id}:durable-worker",
        )
        self._poller_task = poller

        fatal_exc: BaseException | None = None
        try:
            done, _pending = await asyncio.wait(
                {poller, worker},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is not None:
                    fatal_exc = exc
        finally:
            self._stopping.set()
            self._wake_event.set()

            if not poller.done():
                poller.cancel()
            await asyncio.gather(poller, return_exceptions=True)

            # Allow worker to finish its currently in-flight update gracefully
            if not worker.done():
                try:
                    await asyncio.wait_for(worker, timeout=self.drain_timeout_seconds)
                except asyncio.TimeoutError:
                    log.warning(
                        "Worker drain timed out after %.1fs; cancelling in-flight task",
                        self.drain_timeout_seconds,
                    )
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                except asyncio.CancelledError:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

            self._poller_task = None

        if fatal_exc is not None:
            raise fatal_exc
