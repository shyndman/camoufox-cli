"""Single-daemon runtime file ownership: lock, PID file, and Unix socket guard.

Invariants (see ``docs/adr/0001-single-async-daemon-and-shared-browsers.md``):
- Mutual exclusion uses ``fcntl.flock`` via ``filelock.FileLock`` on ``.lock``.
- The ``.lock`` file is NEVER unlinked on release so concurrent daemon spawns
  always synchronize on the same inode.
- Ownership of ``.pid`` and ``.sock`` is tracked via ``FileIdentity(dev, ino)``
  so a losing or overlapping process never unlinks another daemon's files.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from collections.abc import Callable, Coroutine
from typing import Self

import filelock

from ..types import RuntimePaths
from .fs import FileIdentity, file_identity, unlink_if_owned

logger = logging.getLogger(__name__)

LOCK_FILE_MODE: int = 0o600
MAX_COMMAND_LINE_BYTES: int = 1024 * 1024


class DaemonAlreadyRunningError(Exception):
    """Raised when another daemon instance already holds the runtime ``.lock``."""

    def __init__(self, lock_path: str, existing_pid: str) -> None:
        self.lock_path: str = lock_path
        self.existing_pid: str = existing_pid
        super().__init__(
            f"Daemon already running (lock={lock_path}, pid={existing_pid})"
        )


class DaemonRuntimeGuard:
    """Context manager owning the daemon's ``.lock``, ``.pid``, and ``.sock`` lifecycle.

    Acquiring the guard locks ``paths.lock_path`` (non-blocking) and publishes
    the current PID under an inode-tracked ``.pid`` file. Exiting unlinks only
    the ``.sock`` and ``.pid`` inodes created by this process and releases the
    lock while leaving ``.lock`` in place on disk.
    """

    def __init__(self, paths: RuntimePaths) -> None:
        self._paths: RuntimePaths = paths
        self._lock: filelock.FileLock = filelock.FileLock(
            paths.lock_path, mode=LOCK_FILE_MODE
        )
        self._owned_pid_identity: FileIdentity | None = None
        self._owned_socket_identity: FileIdentity | None = None

    def __enter__(self) -> Self:
        """Claim the exclusive daemon lock and record the owning PID file."""
        os.makedirs(self._paths.runtime_dir, exist_ok=True)
        try:
            _ = self._lock.acquire(blocking=False)
        except filelock.Timeout as exc:
            existing_pid = self._read_pid_best_effort()
            logger.info(
                "Daemon already running (lock held on %s, pid=%s); exiting",
                self._paths.lock_path,
                existing_pid,
            )
            raise DaemonAlreadyRunningError(
                self._paths.lock_path, existing_pid
            ) from exc

        logger.info(
            "Claimed daemon lock %s (pid=%d)", self._paths.lock_path, os.getpid()
        )
        try:
            self._write_pid()
        except Exception:
            self._release_lock_quietly()
            raise

        return self

    def __exit__(self, *exc_info: object) -> None:
        """Remove owned ``.sock``/``.pid`` files and release the runtime lock."""
        del exc_info
        # Never unlink lock_path: removing a lock file splits flock waiters
        # across inodes and breaks mutual exclusion across concurrent spawns.
        unlink_if_owned(self._paths.socket_path, self._owned_socket_identity)
        unlink_if_owned(self._paths.pid_path, self._owned_pid_identity)
        self._owned_socket_identity = None
        self._owned_pid_identity = None
        self._release_lock_quietly()
        logger.info(
            "Released daemon runtime guard for %s (pid=%d)",
            self._paths.runtime_dir,
            os.getpid(),
        )

    async def bind_unix_server(
        self,
        client_connected_cb: Callable[
            [asyncio.StreamReader, asyncio.StreamWriter],
            Coroutine[object, object, None],
        ],
        *,
        limit: int = MAX_COMMAND_LINE_BYTES,
    ) -> asyncio.Server:
        """Unlink any stale socket path and bind an async Unix stream server.

        Must be called inside the entered guard so no concurrent daemon is
        racing on the same socket path.
        """
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._paths.socket_path)

        server = await asyncio.start_unix_server(
            client_connected_cb,
            path=self._paths.socket_path,
            backlog=socket.SOMAXCONN,
            limit=limit,
        )
        self._owned_socket_identity = file_identity(self._paths.socket_path)
        logger.info(
            "Daemon listening on %s (pid=%d, backlog=%d)",
            self._paths.socket_path,
            os.getpid(),
            socket.SOMAXCONN,
        )
        return server

    def _write_pid(self) -> None:
        """Replace any stale PID file with this process's PID and record its inode."""
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._paths.pid_path)

        with open(self._paths.pid_path, "w", encoding="utf-8") as f:
            _ = f.write(str(os.getpid()))

        self._owned_pid_identity = file_identity(self._paths.pid_path)

    def _read_pid_best_effort(self) -> str:
        """Read the existing PID file for diagnostics, returning '?' on I/O failure."""
        try:
            with open(self._paths.pid_path, encoding="utf-8") as f:
                return f.read().strip() or "?"
        except OSError:
            return "?"

    def _release_lock_quietly(self) -> None:
        """Release the underlying ``FileLock`` without deleting ``.lock``."""
        with contextlib.suppress(OSError):
            self._lock.release()
