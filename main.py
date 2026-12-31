"""Unified single-process entrypoint for keefufuboot multi-bot runtime."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from kf_bots.bots.registry import list_registered_plugins
from kf_bots.common.config_loader import ConfigValidationError, load_system_config
from kf_bots.common.logging_setup import setup_logging
from kf_bots.common.process_lock import ProcessLock, ProcessLockError
from kf_bots.manager.bot_manager import BotManager

log = logging.getLogger("kf_bots.main")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="keefufuboot unified multi-bot runner"
    )
    parser.add_argument(
        "--project-root",
        default=".",
        help="Project root directory (default: current directory)",
    )
    parser.add_argument(
        "--config-dir",
        default=None,
        help="Override config directory path (default: <project-root>/config)",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration files and exit without starting bots",
    )
    return parser.parse_args(argv)


async def _run_manager(manager: BotManager) -> None:
    loop = asyncio.get_running_loop()

    def _on_signal(sig: signal.Signals) -> None:
        log.info("Received signal %s; initiating graceful shutdown...", sig.name)
        manager.request_shutdown()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal, sig)
        except NotImplementedError:
            pass

    await manager.run()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    project_root = Path(args.project_root).resolve()

    try:
        system_config = load_system_config(
            project_root=project_root,
            config_dir=args.config_dir,
            known_plugins=list_registered_plugins(),
        )
    except ConfigValidationError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return 2

    if args.check_config:
        print(
            f"[CONFIG OK] Loaded {len(system_config.instances)} bot instance(s): "
            + ", ".join(
                f"{inst.id}(plugin={inst.plugin}, group={inst.admin_group_id})"
                for inst in system_config.instances
            )
        )
        return 0

    setup_logging(system_config.app.logging)
    log.info(
        "Loaded configuration for %s: instances=%s",
        system_config.app.name,
        [inst.id for inst in system_config.instances],
    )

    try:
        with ProcessLock(system_config.app.lock_file):
            manager = BotManager(system_config)
            asyncio.run(_run_manager(manager))
    except ProcessLockError as exc:
        log.error("%s", exc)
        return 3
    except KeyboardInterrupt:
        log.info("Interrupted by user.")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
