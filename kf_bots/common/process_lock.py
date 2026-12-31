"""Single-process exclusive file lock to prevent duplicate polling instances."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import IO


class ProcessLockError(RuntimeError):
    """Raised when another keefufuboot process already holds the lock."""


class ProcessLock:
    """POSIX fcntl exclusive non-blocking file lock."""

    def __init__(self, lock_path: str | Path):
        self.lock_path = Path(lock_path)
        self._fp: IO[str] | None = None

    def acquire(self) -> None:
        if self._fp is not None:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fp.seek(0)
            existing_pid = fp.read().strip() or "unknown"
            fp.close()
            raise ProcessLockError(
                f"检测到已有主进程正在运行 (lock={self.lock_path}, pid={existing_pid})，"
                "拒绝重复启动以防止 Telegram 409 Conflict 冲突"
            ) from exc

        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        if self._fp is None:
            return
        fp = self._fp
        self._fp = None
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        finally:
            fp.close()

    def __enter__(self) -> "ProcessLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
