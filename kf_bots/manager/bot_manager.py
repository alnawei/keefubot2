"""Multi-bot supervisor coordinating independent BotRunner tasks in one process."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from kf_bots.common.config_schema import BotInstanceConfig, LoadedSystemConfig, QueueConfig
from kf_bots.filters.pipeline import GlobalFilterEngine
from kf_bots.queue.durable_queue import DurableUpdateQueue

from .runner import ApplicationFactory, BotHealthSnapshot, BotRunner, ConfigureCallback

log = logging.getLogger(__name__)


class BotManager:
    """Orchestrates multiple isolated BotRunners on a single asyncio event loop.

    Intentionally avoids asyncio.TaskGroup because TaskGroup cancels all sibling tasks
    when one fails. Each BotRunner runs in an independent Task with internal fault barriers.
    """

    def __init__(
        self,
        system_config: LoadedSystemConfig,
        *,
        application_factory: ApplicationFactory | None = None,
        configure_application: ConfigureCallback | None = None,
        db_manager_factory: Callable[[BotInstanceConfig], Any] | None = None,
        queue_factory: Callable[[BotInstanceConfig, QueueConfig], DurableUpdateQueue] | None = None,
    ):
        self.system_config = system_config
        # Single shared global filter engine instance used identically by all bots
        self.filter_engine = GlobalFilterEngine(system_config.global_filters)
        self._runners: dict[str, BotRunner] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._shutdown_event: asyncio.Event | None = None

        for inst in system_config.instances:
            self._runners[inst.id] = BotRunner(
                instance_cfg=inst,
                global_filters=system_config.global_filters,
                filter_engine=self.filter_engine,
                queue_cfg=system_config.app.queue,
                lifecycle_cfg=system_config.app.lifecycle,
                application_factory=application_factory,
                configure_application=configure_application,
                db_manager_factory=db_manager_factory,
                queue_factory=queue_factory,
            )

    @property
    def runners(self) -> dict[str, BotRunner]:
        return dict(self._runners)

    def get_health_report(self) -> dict[str, BotHealthSnapshot]:
        return {
            bot_id: runner.health_snapshot()
            for bot_id, runner in self._runners.items()
        }

    async def start(self) -> None:
        """Spawn an independent asyncio Task for every enabled bot instance."""
        if self._tasks:
            raise RuntimeError("BotManager has already been started")

        self._shutdown_event = asyncio.Event()
        log.info(
            "Starting BotManager with %d isolated bot instance(s): %s",
            len(self._runners),
            ", ".join(self._runners.keys()),
        )
        for bot_id, runner in self._runners.items():
            self._tasks[bot_id] = asyncio.create_task(
                runner.run_forever(),
                name=f"bot-runner:{bot_id}",
            )

    def request_shutdown(self) -> None:
        """Trigger graceful shutdown across all bots (safe to call from signal handlers)."""
        log.info("Shutdown requested for BotManager.")
        if self._shutdown_event is not None:
            self._shutdown_event.set()
        for runner in self._runners.values():
            runner.request_stop()

    async def wait_until_stopped(self) -> None:
        """Block until either shutdown is requested or all bot tasks exit."""
        if not self._tasks:
            return
        assert self._shutdown_event is not None

        shutdown_waiter = asyncio.create_task(
            self._shutdown_event.wait(),
            name="bot-manager:shutdown-waiter",
        )
        all_tasks_waiter = asyncio.create_task(
            self._wait_all_runners(),
            name="bot-manager:all-runners-waiter",
        )
        try:
            await asyncio.wait(
                {shutdown_waiter, all_tasks_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (shutdown_waiter, all_tasks_waiter):
                if not t.done():
                    t.cancel()
            await asyncio.gather(shutdown_waiter, all_tasks_waiter, return_exceptions=True)

    async def _wait_all_runners(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def shutdown(self, timeout: float | None = None) -> dict[str, BotHealthSnapshot]:
        """Gracefully stop all bots in parallel within timeout and return final health report."""
        self.request_shutdown()
        if not self._tasks:
            return self.get_health_report()

        effective_timeout = (
            timeout
            if timeout is not None
            else self.system_config.app.lifecycle.shutdown_timeout_seconds
        )
        tasks = list(self._tasks.values())
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            log.warning(
                "Graceful shutdown timed out after %.1fs; force-cancelling remaining tasks",
                effective_timeout,
            )
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._tasks.clear()
            self.filter_engine.close()

        report = self.get_health_report()
        log.info(
            "BotManager shutdown complete. Final states: %s",
            {k: v.status.value for k, v in report.items()},
        )
        return report

    async def run(self) -> dict[str, BotHealthSnapshot]:
        """Start all bots, wait until stopped, and always run graceful shutdown."""
        await self.start()
        try:
            await self.wait_until_stopped()
        finally:
            report = await self.shutdown()
        return report
