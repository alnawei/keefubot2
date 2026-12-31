"""Isolated single-bot lifecycle runner (PTB 21.3 + DurableUpdateQueue)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from kf_bots.common.config_schema import (
    BotInstanceConfig,
    GlobalFiltersConfig,
    LifecycleConfig,
    QueueConfig,
)
from kf_bots.common.logging_setup import set_current_bot_id
from kf_bots.filters.pipeline import GlobalFilterEngine
from kf_bots.queue.durable_queue import DurableUpdateQueue, FatalBotError

log = logging.getLogger(__name__)


class BotStatus(str, Enum):
    PENDING = "pending"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED_FATAL = "failed_fatal"


@dataclass(frozen=True)
class BotHealthSnapshot:
    bot_id: str
    plugin: str
    admin_group_id: int
    status: BotStatus
    restart_count: int
    last_error: str | None
    started_at: float | None
    updated_at: float


ApplicationFactory = Callable[[BotInstanceConfig], Any]
ConfigureCallback = Callable[[Any, "BotRunner"], Optional[Awaitable[None]]]


def _default_ptb_application_factory(instance_cfg: BotInstanceConfig) -> Any:
    """Build an isolated python-telegram-bot 21.x Application with per-bot PicklePersistence."""
    from telegram.ext import ApplicationBuilder, PicklePersistence  # type: ignore

    instance_cfg.data_dir.mkdir(parents=True, exist_ok=True)
    persistence = PicklePersistence(filepath=str(instance_cfg.persistence_path))
    return (
        ApplicationBuilder()
        .token(instance_cfg.bot_token)
        .persistence(persistence=persistence)
        .connect_timeout(15.0)
        .read_timeout(20.0)
        .write_timeout(20.0)
        .pool_timeout(10.0)
        .build()
    )


def _is_auth_fatal_error(exc: BaseException) -> bool:
    cls_names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(cls_names.intersection({"InvalidToken", "Unauthorized", "FatalBotError"}))


class BotRunner:
    """Manages one bot instance's complete, fault-isolated lifecycle."""

    def __init__(
        self,
        *,
        instance_cfg: BotInstanceConfig,
        global_filters: GlobalFiltersConfig,
        filter_engine: GlobalFilterEngine | None = None,
        queue_cfg: QueueConfig,
        lifecycle_cfg: LifecycleConfig,
        application_factory: ApplicationFactory | None = None,
        configure_application: ConfigureCallback | None = None,
        db_manager_factory: Callable[[BotInstanceConfig], Any] | None = None,
        queue_factory: Callable[[BotInstanceConfig, QueueConfig], DurableUpdateQueue] | None = None,
    ):
        self.instance_cfg = instance_cfg
        self.global_filters = global_filters
        self.filter_engine = filter_engine or GlobalFilterEngine(global_filters)
        self.queue_cfg = queue_cfg
        self.lifecycle_cfg = lifecycle_cfg

        self._application_factory = application_factory or _default_ptb_application_factory
        self._configure_application = configure_application
        self._db_manager_factory = db_manager_factory
        self._queue_factory = queue_factory

        self.db_manager: Any = None
        self.ticket_repo: Any = None
        self.queue: DurableUpdateQueue | None = None
        self.runtime: Any = None

        self._status: BotStatus = BotStatus.PENDING
        self._restart_count: int = 0
        self._last_error: str | None = None
        self._started_at: float | None = None
        self._updated_at: float = time.time()
        self._stop_event: asyncio.Event | None = None
        self._stop_requested: bool = False

    @property
    def bot_id(self) -> str:
        return self.instance_cfg.id

    @property
    def status(self) -> BotStatus:
        return self._status

    def _set_status(self, status: BotStatus, error: str | None = None) -> None:
        self._status = status
        if error is not None:
            self._last_error = error
        self._updated_at = time.time()

    def health_snapshot(self) -> BotHealthSnapshot:
        return BotHealthSnapshot(
            bot_id=self.bot_id,
            plugin=self.instance_cfg.plugin,
            admin_group_id=self.instance_cfg.admin_group_id,
            status=self._status,
            restart_count=self._restart_count,
            last_error=self._last_error,
            started_at=self._started_at,
            updated_at=self._updated_at,
        )

    def request_stop(self) -> None:
        """Non-blocking stop trigger for this runner and its active queue."""
        self._stop_requested = True
        if self._stop_event is not None:
            self._stop_event.set()
        if self.queue is not None:
            self.queue.request_stop()
        if self._status in (BotStatus.STARTING, BotStatus.RUNNING, BotStatus.DEGRADED):
            self._set_status(BotStatus.STOPPING)

    def _build_database(self) -> tuple[Any, Any]:
        if self._db_manager_factory is not None:
            db_mgr = self._db_manager_factory(self.instance_cfg)
            return db_mgr, None

        from kf_bots.database.manager import DatabaseManager
        from kf_bots.database.repository import TicketRepository

        db_mgr = DatabaseManager(
            bot_id=self.bot_id,
            db_path=self.instance_cfg.business_db_path,
        )
        repo = TicketRepository(
            db_manager=db_mgr,
            admin_group_id=self.instance_cfg.admin_group_id,
        )
        return db_mgr, repo

    def _build_queue(self) -> DurableUpdateQueue:
        if self._queue_factory is not None:
            return self._queue_factory(self.instance_cfg, self.queue_cfg)

        return DurableUpdateQueue(
            bot_id=self.bot_id,
            db_path=self.instance_cfg.durable_inbox_path,
            poll_timeout=self.queue_cfg.poll_timeout,
            lease_seconds=self.queue_cfg.lease_seconds,
            idle_poll_seconds=self.queue_cfg.idle_poll_seconds,
            drain_timeout_seconds=self.queue_cfg.drain_timeout_seconds,
        )

    async def _run_once(self) -> None:
        assert self._stop_event is not None
        self.instance_cfg.data_dir.mkdir(parents=True, exist_ok=True)
        self._set_status(BotStatus.STARTING)

        db_mgr, repo = self._build_database()
        self.db_manager = db_mgr
        self.ticket_repo = repo

        queue = self._build_queue()
        self.queue = queue

        application: Any = None
        initialized = False
        started = False

        try:
            if db_mgr is not None and hasattr(db_mgr, "init_schema"):
                await asyncio.to_thread(db_mgr.init_schema)

            application = self._application_factory(self.instance_cfg)

            if self._configure_application is not None:
                maybe_coro = self._configure_application(application, self)
                if asyncio.iscoroutine(maybe_coro):
                    await maybe_coro
            elif db_mgr is not None and repo is not None:
                from kf_bots.bots.registry import create_plugin
                from kf_bots.core.dispatcher import register_core_handlers
                from kf_bots.core.runtime import BotRuntime

                plugin = create_plugin(self.instance_cfg.plugin)
                runtime = BotRuntime(
                    instance_cfg=self.instance_cfg,
                    global_filters=self.global_filters,
                    filter_engine=self.filter_engine,
                    db_manager=db_mgr,
                    ticket_repo=repo,
                    queue=queue,
                    plugin=plugin,
                )
                self.runtime = runtime
                register_core_handlers(application, runtime)

            try:
                await application.initialize()
                initialized = True
            except Exception as exc:
                if _is_auth_fatal_error(exc):
                    raise FatalBotError(f"Application initialize failed (auth): {exc}") from exc
                raise

            # Clear any leftover webhook without dropping pending updates
            try:
                await application.bot.delete_webhook(drop_pending_updates=False)
            except Exception as exc:
                if _is_auth_fatal_error(exc):
                    raise FatalBotError(f"delete_webhook failed (auth): {exc}") from exc
                raise

            # Start PTB Application (activates JobQueue & persistence), NOT updater.start_polling()
            await application.start()
            started = True

            updater = getattr(application, "updater", None)
            if updater is not None and getattr(updater, "running", False):
                raise FatalBotError(
                    "PTB built-in updater polling must NOT run alongside DurableUpdateQueue"
                )

            self._started_at = time.time()
            self._set_status(BotStatus.RUNNING)
            log.info(
                "Bot instance started (plugin=%s, admin_group_id=%s, data_dir=%s)",
                self.instance_cfg.plugin,
                self.instance_cfg.admin_group_id,
                self.instance_cfg.data_dir,
            )

            if self._stop_event.is_set():
                queue.request_stop()

            await queue.run(application)

        finally:
            try:
                if started and application is not None and getattr(application, "running", True):
                    await application.stop()
            except Exception:
                log.exception("Error during application.stop()")
            finally:
                try:
                    if initialized and application is not None:
                        await application.shutdown()
                except Exception:
                    log.exception("Error during application.shutdown()")
                finally:
                    queue.close()
                    self.queue = None
                    if db_mgr is not None and hasattr(db_mgr, "dispose"):
                        try:
                            await asyncio.to_thread(db_mgr.dispose)
                        except Exception:
                            log.exception("Error during db_manager.dispose()")
                    self.db_manager = None
                    self.ticket_repo = None
                    self.runtime = None

    async def run_forever(self) -> None:
        """Supervisor loop: keeps this bot isolated so failures never crash sibling bots."""
        # Bind bot_id into this asyncio Task's ContextVar (inherited by child poller/worker tasks)
        set_current_bot_id(self.bot_id)
        self._stop_event = asyncio.Event()
        if self._stop_requested:
            self._stop_event.set()

        while not self._stop_event.is_set():
            cycle_start = time.monotonic()
            try:
                await self._run_once()
                if self._stop_event.is_set():
                    break
                # Clean return without stop signal shouldn't happen; guard against tight loop
                log.warning("Bot loop exited unexpectedly without stop signal; restarting")
            except asyncio.CancelledError:
                self._stop_event.set()
                break
            except FatalBotError as exc:
                self._set_status(BotStatus.FAILED_FATAL, str(exc))
                log.error(
                    "Bot isolated permanently due to fatal error (sibling bots unaffected): %s",
                    exc,
                )
                return
            except Exception as exc:
                # Reset restart counter if the bot stayed healthy for at least 60 seconds
                if time.monotonic() - cycle_start >= 60.0:
                    self._restart_count = 0

                self._restart_count += 1
                self._set_status(BotStatus.DEGRADED, repr(exc))
                log.exception(
                    "Bot crashed (restart %s/%s); sibling bots continue running",
                    self._restart_count,
                    self.lifecycle_cfg.max_consecutive_restarts,
                )

                if self._restart_count > self.lifecycle_cfg.max_consecutive_restarts:
                    msg = (
                        f"Exceeded max consecutive restarts "
                        f"({self.lifecycle_cfg.max_consecutive_restarts}): {exc}"
                    )
                    self._set_status(BotStatus.FAILED_FATAL, msg)
                    log.error("Bot isolated after repeated crashes: %s", msg)
                    return

                delay = min(
                    self.lifecycle_cfg.restart_base_delay_seconds
                    * (2 ** (self._restart_count - 1)),
                    self.lifecycle_cfg.restart_max_delay_seconds,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

        self._set_status(BotStatus.STOPPED)
        log.info("Bot instance stopped cleanly.")
