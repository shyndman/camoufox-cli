"""Single async Unix socket server for the camoufox-cli daemon."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import signal
import socket
import time
from dataclasses import dataclass, field
from typing import NamedTuple

from .browser import BrowserManager
from .commands import execute_command, parse_command_model
from .models import (
    CloseCommand,
    ErrorResponse,
    InstallCommand,
    OkResponse,
    OpenCommand,
    Response,
    ResponseData,
    SessionCommand,
    SessionCommandBase,
    SessionsCommand,
)
from .protocol import error_response, ok_response, parse_command, serialize_response
from .types import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_RUNTIME_DIR,
    RuntimePaths,
    resolve_runtime_paths,
)

logger = logging.getLogger(__name__)

READ_CHUNK_SIZE: int = 4096
IDLE_CHECK_INTERVAL_SECONDS: float = 1.0
LOCK_FILE_MODE: int = 0o600


class _FileIdentity(NamedTuple):
    dev: int
    ino: int


class _CommandOutcome(NamedTuple):
    response: Response
    shutdown_reason: str | None = None


def _file_identity(path: str) -> _FileIdentity | None:
    """Return ``(st_dev, st_ino)`` for ``path``, or ``None`` if missing."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return _FileIdentity(dev=st.st_dev, ino=st.st_ino)


@dataclass
class SessionState:
    """Per-Session state hosted inside the single daemon."""

    name: str
    browser_id: str
    manager: BrowserManager
    timeout: float
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_activity: float = field(default_factory=time.monotonic)
    # Signature of the live tab set after the previous command, used to inject
    # the current tab list whenever the set of tabs changes for this Session.
    last_tab_sig: frozenset[int] | None = None
    in_flight: int = 0


class DaemonServer:
    """Single async daemon hosting concurrent Standalone Sessions."""

    def __init__(
        self,
        *,
        runtime_dir: str = DEFAULT_RUNTIME_DIR,
        default_timeout: float = DEFAULT_IDLE_TIMEOUT,
    ) -> None:
        self.paths: RuntimePaths = resolve_runtime_paths(runtime_dir)
        self.default_timeout: float = default_timeout
        self._sessions: dict[str, SessionState] = {}
        self._ever_launched_browser: bool = False
        self._stop_event: asyncio.Event = asyncio.Event()
        self._last_daemon_activity: float = time.monotonic()
        self._lock_fd: int | None = None
        self._owned_pid_identity: _FileIdentity | None = None
        self._owned_socket_identity: _FileIdentity | None = None

    @property
    def socket_path(self) -> str:
        return self.paths.socket_path

    @property
    def pid_path(self) -> str:
        return self.paths.pid_path

    @property
    def lock_path(self) -> str:
        return self.paths.lock_path

    def start(self, *, install_signals: bool = True) -> None:
        """Run the async daemon server until shutdown."""
        _ = asyncio.run(self.serve(install_signals=install_signals))

    async def serve(self, *, install_signals: bool = True) -> bool:
        """Claim daemon lock, bind Unix socket, and serve until shutdown."""
        lock_fd = self._acquire_lock()
        if lock_fd is None:
            return False

        self._lock_fd = lock_fd
        self._stop_event = asyncio.Event()
        self._last_daemon_activity = time.monotonic()

        server: asyncio.Server | None = None
        watchdog: asyncio.Task[None] | None = None
        loop = asyncio.get_running_loop()
        installed_signals: tuple[signal.Signals, ...] = ()

        try:
            server = await self._bind_socket()
            if install_signals:
                installed_signals = self._install_signal_handlers(loop)
            watchdog = asyncio.create_task(self._idle_watchdog())
            _ = await self._stop_event.wait()
        finally:
            self._remove_signal_handlers(loop, installed_signals)
            await self._teardown_server(server, watchdog)

        return True

    async def _bind_socket(self) -> asyncio.Server:
        self._write_pid()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.paths.socket_path)

        server = await asyncio.start_unix_server(
            self._handle_connection,
            path=self.paths.socket_path,
            backlog=socket.SOMAXCONN,
        )
        self._owned_socket_identity = _file_identity(self.paths.socket_path)
        logger.info(
            "Daemon listening on %s (pid=%d, backlog=%d, default_timeout=%ss)",
            self.paths.socket_path,
            os.getpid(),
            socket.SOMAXCONN,
            self.default_timeout,
        )
        return server

    async def _teardown_server(
        self, server: asyncio.Server | None, watchdog: asyncio.Task[None] | None
    ) -> None:
        if watchdog is not None:
            _ = watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog

        if server is not None:
            server.close()
            await server.wait_closed()

        await self._shutdown_all_sessions()
        self._cleanup_owned_files()
        self._release_lock()
        logger.info("Daemon shut down (pid=%d)", os.getpid())

    def _acquire_lock(self) -> int | None:
        os.makedirs(self.paths.runtime_dir, exist_ok=True)
        fd = os.open(self.paths.lock_path, os.O_CREAT | os.O_RDWR, LOCK_FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            existing_pid = self._read_pid_best_effort()
            logger.info(
                "Daemon already running (lock held on %s, pid=%s); exiting",
                self.paths.lock_path,
                existing_pid,
            )
            return None

        logger.info(
            "Claimed daemon lock %s (pid=%d)", self.paths.lock_path, os.getpid()
        )
        return fd

    def _read_pid_best_effort(self) -> str:
        try:
            with open(self.paths.pid_path, encoding="utf-8") as f:
                return f.read().strip() or "?"
        except OSError:
            return "?"

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            fd = self._lock_fd
            self._lock_fd = None
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _write_pid(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.paths.pid_path)
        with open(self.paths.pid_path, "w", encoding="utf-8") as f:
            _ = f.write(str(os.getpid()))
        self._owned_pid_identity = _file_identity(self.paths.pid_path)

    def _cleanup_owned_files(self) -> None:
        # Never unlink lock_path: removing a lock file breaks flock mutual
        # exclusion across concurrent daemon spawns.
        self._unlink_if_owned(self.paths.socket_path, self._owned_socket_identity)
        self._unlink_if_owned(self.paths.pid_path, self._owned_pid_identity)
        self._owned_socket_identity = None
        self._owned_pid_identity = None

    def _unlink_if_owned(self, path: str, owned_identity: _FileIdentity | None) -> None:
        if owned_identity is None:
            return
        if _file_identity(path) == owned_identity:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)

    async def _read_command_line(self, reader: asyncio.StreamReader) -> str:
        data = b""

        while True:
            chunk = await reader.read(READ_CHUNK_SIZE)
            if not chunk:
                break

            data += chunk
            if b"\n" in data:
                break

        return data.decode("utf-8").strip()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._last_daemon_activity = time.monotonic()

        try:
            line = await self._read_command_line(reader)
            if not line:
                logger.debug(
                    "Ignoring empty connection probe on %s", self.paths.socket_path
                )
                return

            outcome = await self._process_line(line)

            writer.write(serialize_response(outcome.response))
            await writer.drain()

            if isinstance(outcome.response, ErrorResponse):
                logger.warning(
                    "Command (%s) returned error: %s",
                    outcome.response.id,
                    outcome.response.error,
                )

            if outcome.shutdown_reason is not None:
                self._request_shutdown(outcome.shutdown_reason)
        except Exception as e:
            logger.warning("Connection error: %s", e, exc_info=True)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _process_line(self, line: str) -> _CommandOutcome:
        try:
            raw = parse_command(line)
        except ValueError as e:
            return _CommandOutcome(error_response("?", f"Invalid JSON: {e}"))

        parsed = parse_command_model(raw)
        if isinstance(parsed, ErrorResponse):
            return _CommandOutcome(parsed)

        logger.info(
            "Handling command %s (%s) session=%s",
            parsed.action,
            parsed.id,
            parsed.session if isinstance(parsed, SessionCommandBase) else "-",
        )

        if isinstance(parsed, SessionsCommand):
            return _CommandOutcome(
                ok_response(parsed.id, {"sessions": self._active_session_names()})
            )
        if isinstance(parsed, InstallCommand):
            return _CommandOutcome(
                error_response(parsed.id, f"Unknown action: {parsed.action}")
            )
        if isinstance(parsed, OpenCommand):
            return await self._handle_open(parsed)
        if isinstance(parsed, CloseCommand):
            return await self._handle_close(parsed)
        return _CommandOutcome(await self._handle_session_command(parsed))

    def _get_or_create_session(self, cmd: OpenCommand) -> SessionState:
        state = self._sessions.get(cmd.session)
        if state is None:
            browser_id = cmd.session
            manager = BrowserManager(session=cmd.session, browser_id=browser_id)
            state = SessionState(
                name=cmd.session,
                browser_id=browser_id,
                manager=manager,
                timeout=cmd.params.timeout,
            )
            self._sessions[cmd.session] = state
            logger.info(
                "Created Session state session=%s browser=%s (timeout=%ss)",
                state.name,
                state.browser_id,
                state.timeout,
            )
        return state

    async def _handle_open(self, cmd: OpenCommand) -> _CommandOutcome:
        while True:
            state = self._get_or_create_session(cmd)
            async with state.command_lock:
                if self._sessions.get(cmd.session) is not state:
                    continue

                state.in_flight += 1
                state.last_activity = time.monotonic()
                try:
                    response = await execute_command(state.manager, cmd)
                    if state.manager.is_running:
                        self._ever_launched_browser = True
                        await self._inject_tab_changes(state, response)
                        return _CommandOutcome(response)

                    # Launch failed or did not start a Browser; drop partial state
                    # so subsequent retries start clean.
                    if self._sessions.get(cmd.session) is state:
                        _ = self._sessions.pop(cmd.session, None)
                    logger.info(
                        "Cleaned up non-running Session session=%s browser=%s "
                        + "after open",
                        state.name,
                        state.browser_id,
                    )
                    shutdown_reason = (
                        "last Browser closed"
                        if self._ever_launched_browser and not self._sessions
                        else None
                    )
                    return _CommandOutcome(response, shutdown_reason)
                finally:
                    state.in_flight -= 1
                    state.last_activity = time.monotonic()

    async def _handle_close(self, cmd: CloseCommand) -> _CommandOutcome:
        state = self._sessions.get(cmd.session)
        if state is None:
            logger.info("Close requested for inactive session=%s", cmd.session)
            return _CommandOutcome(ok_response(cmd.id, {"closed": True}))

        async with state.command_lock:
            if self._sessions.get(cmd.session) is not state:
                return _CommandOutcome(ok_response(cmd.id, {"closed": True}))

            state.in_flight += 1
            try:
                response = await execute_command(state.manager, cmd)
                _ = self._sessions.pop(cmd.session, None)
                logger.info(
                    "Closed Session session=%s browser=%s (remaining=%d)",
                    state.name,
                    state.browser_id,
                    len(self._sessions),
                )
            finally:
                state.in_flight -= 1

        shutdown_reason = (
            "last Browser closed"
            if self._ever_launched_browser and not self._sessions
            else None
        )
        return _CommandOutcome(response, shutdown_reason)

    @staticmethod
    def _not_launched_error(cmd: SessionCommand) -> ErrorResponse:
        return error_response(
            cmd.id,
            f"Session '{cmd.session}' has no running Browser (not launched). "
            + "Send 'open' command first.",
        )

    async def _handle_session_command(self, cmd: SessionCommand) -> Response:
        state = self._sessions.get(cmd.session)
        if state is None:
            return self._not_launched_error(cmd)

        async with state.command_lock:
            if self._sessions.get(cmd.session) is not state:
                return self._not_launched_error(cmd)

            state.in_flight += 1
            state.last_activity = time.monotonic()
            try:
                response = await execute_command(state.manager, cmd)
                await self._inject_tab_changes(state, response)
                return response
            finally:
                state.in_flight -= 1
                state.last_activity = time.monotonic()

    def _active_session_names(self) -> list[str]:
        return sorted(
            name for name, state in self._sessions.items() if state.manager.is_running
        )

    async def _inject_tab_changes(
        self, state: SessionState, response: Response
    ) -> None:
        """Append the Session's current tab list when its tab set changed."""
        if not isinstance(response, OkResponse) or not state.manager.is_running:
            return
        try:
            pages = state.manager.get_context().pages
        except RuntimeError:
            return
        sig = frozenset(id(p) for p in pages)
        if sig == state.last_tab_sig:
            return
        state.last_tab_sig = sig
        if response.data is None:
            response.data = ResponseData()
        if response.data.tabs is None:
            response.data.tabs = await state.manager.get_tabs()

    async def _idle_watchdog(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(IDLE_CHECK_INTERVAL_SECONDS)
            now = time.monotonic()

            for state in list(self._sessions.values()):
                if (
                    state.in_flight == 0
                    and not state.command_lock.locked()
                    and now - state.last_activity > state.timeout
                ):
                    await self._reap_idle_session(state)

            if (
                not self._sessions
                and not self._ever_launched_browser
                and now - self._last_daemon_activity > self.default_timeout
            ):
                self._request_shutdown(
                    f"idle timeout ({self.default_timeout}s) with no Browser launched"
                )
                break

    async def _reap_idle_session(self, state: SessionState) -> None:
        async with state.command_lock:
            if self._sessions.get(state.name) is not state:
                return
            if state.in_flight > 0:
                return
            idle_for = time.monotonic() - state.last_activity
            if idle_for <= state.timeout:
                return

            logger.info(
                "Session idle timeout reached (%.1fs > %ss); "
                + "closing session=%s browser=%s",
                idle_for,
                state.timeout,
                state.name,
                state.browser_id,
            )
            await state.manager.close()
            _ = self._sessions.pop(state.name, None)

        if self._ever_launched_browser and not self._sessions:
            self._request_shutdown("last Browser closed after idle timeout")

    async def _shutdown_all_sessions(self) -> None:
        for state in list(self._sessions.values()):
            logger.info(
                "Closing session=%s browser=%s during daemon shutdown",
                state.name,
                state.browser_id,
            )
            await state.manager.close()
        self._sessions.clear()

    def _install_signal_handlers(
        self, loop: asyncio.AbstractEventLoop
    ) -> tuple[signal.Signals, ...]:
        handled = (signal.SIGTERM, signal.SIGINT)
        for sig in handled:
            loop.add_signal_handler(sig, self._request_shutdown, f"signal {sig.name}")
        return handled

    def _remove_signal_handlers(
        self,
        loop: asyncio.AbstractEventLoop,
        signals: tuple[signal.Signals, ...],
    ) -> None:
        for sig in signals:
            _ = loop.remove_signal_handler(sig)

    def _request_shutdown(self, reason: str) -> None:
        if not self._stop_event.is_set():
            logger.info("Shutdown requested (%s)", reason)
            self._stop_event.set()
