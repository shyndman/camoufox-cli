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

from .browser import BrowserRuntime
from .commands import execute_command, parse_command_model
from .foundation.fs import FileIdentity, file_identity, unlink_if_owned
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
    SessionInfo,
    SessionsCommand,
)
from .protocol import error_response, ok_response, parse_command, serialize_response
from .session import Session
from .types import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_RUNTIME_DIR,
    RuntimePaths,
    resolve_runtime_paths,
)

logger = logging.getLogger(__name__)

READ_CHUNK_SIZE: int = 4096
IDLE_CHECK_INTERVAL_S: float = 1.0
LOCK_FILE_MODE: int = 0o600


class _CommandOutcome(NamedTuple):
    response: Response
    shutdown_reason: str | None = None


@dataclass
class SharedBrowserEntry:
    """Active or launching Shared Browser and its attached Tenant Session names."""

    name: str
    browser: BrowserRuntime
    sessions: set[str] = field(default_factory=set)


@dataclass
class SessionState:
    """Per-Session state hosted inside the single daemon."""

    session: Session
    timeout_s: float
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Serializes commands and idle reaping for this Session so concurrent
    requests on the same Session never race on its Tabs, refs, or history."""
    last_activity: float = field(default_factory=time.monotonic)
    last_tab_sig: frozenset[int] | None = None
    """Object-id signature of the Session's live Tab set after the previous
    command, used to detect Tab changes for Tab-list injection."""
    in_flight: int = 0

    @property
    def name(self) -> str:
        return self.session.name

    @property
    def browser_id(self) -> str:
        return self.session.browser_id

    @property
    def share(self) -> str | None:
        return self.session.share


class DaemonServer:
    """Single async daemon hosting Standalone and Tenant Sessions."""

    def __init__(
        self,
        *,
        runtime_dir: str = DEFAULT_RUNTIME_DIR,
        default_timeout_s: float = DEFAULT_IDLE_TIMEOUT,
    ) -> None:
        self.paths: RuntimePaths = resolve_runtime_paths(runtime_dir)
        self.default_timeout_s: float = default_timeout_s
        self._sessions: dict[str, SessionState] = {}
        self._shared_browsers: dict[str, SharedBrowserEntry] = {}
        self._ever_launched_browser: bool = False
        self._stop_event: asyncio.Event = asyncio.Event()
        self._last_daemon_activity: float = time.monotonic()
        self._lock_fd: int | None = None
        self._owned_pid_identity: FileIdentity | None = None
        self._owned_socket_identity: FileIdentity | None = None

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
        self._owned_socket_identity = file_identity(self.paths.socket_path)
        logger.info(
            "Daemon listening on %s (pid=%d, backlog=%d, default_timeout_s=%ss)",
            self.paths.socket_path,
            os.getpid(),
            socket.SOMAXCONN,
            self.default_timeout_s,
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
        self._owned_pid_identity = file_identity(self.paths.pid_path)

    def _cleanup_owned_files(self) -> None:
        # Never unlink lock_path: removing a lock file breaks flock mutual
        # exclusion across concurrent daemon spawns.
        unlink_if_owned(self.paths.socket_path, self._owned_socket_identity)
        unlink_if_owned(self.paths.pid_path, self._owned_pid_identity)
        self._owned_socket_identity = None
        self._owned_pid_identity = None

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
            "Handling command %s (%s) session=%s share=%s",
            parsed.action,
            parsed.id,
            parsed.session if isinstance(parsed, SessionCommandBase) else "-",
            parsed.share if isinstance(parsed, SessionCommandBase) else None,
        )

        if isinstance(parsed, SessionsCommand):
            return _CommandOutcome(
                ok_response(parsed.id, ResponseData(sessions=self._active_sessions()))
            )
        if isinstance(parsed, InstallCommand):
            return _CommandOutcome(
                error_response(parsed.id, f"Unknown action: {parsed.action}")
            )
        if isinstance(parsed, OpenCommand):
            return await self._handle_open(parsed)
        if isinstance(parsed, CloseCommand):
            return await self._handle_close(parsed)
        return await self._handle_session_command(parsed)

    def _validate_namespace(self, cmd: SessionCommandBase) -> str | None:
        """Enforce the flat Session / Shared Browser namespace and share bindings."""
        if cmd.share is not None and cmd.share == cmd.session:
            return (
                f"Session and Shared Browser cannot use the same name '{cmd.session}'."
            )

        if cmd.session in self._shared_browsers:
            return (
                f"'{cmd.session}' is an active Shared Browser and cannot be "
                + "used as a Session name."
            )

        if cmd.share is not None and cmd.share in self._sessions:
            target = self._sessions[cmd.share]
            if target.share is None:
                return (
                    f"'{cmd.share}' is an active Standalone Session and cannot "
                    + "be shared."
                )
            return (
                f"'{cmd.share}' is an active Tenant Session and cannot be used "
                + "as a Shared Browser name."
            )

        existing = self._sessions.get(cmd.session)
        if existing is not None and cmd.share is not None:
            if existing.share is None:
                return (
                    f"Session '{cmd.session}' is an active Standalone Session "
                    + f"and cannot attach to Shared Browser '{cmd.share}'."
                )
            if existing.share != cmd.share:
                return (
                    f"Session '{cmd.session}' is already attached to Shared "
                    + f"Browser '{existing.share}', not '{cmd.share}'."
                )

        return None

    def _get_or_create_session(self, cmd: OpenCommand) -> SessionState:
        state = self._sessions.get(cmd.session)
        if state is not None:
            return state

        if cmd.share is None:
            browser = BrowserRuntime(browser_id=cmd.session, shared=False)
            session = Session(name=cmd.session, browser=browser, share=None)
        else:
            entry = self._shared_browsers.get(cmd.share)
            if entry is None:
                browser = BrowserRuntime(browser_id=cmd.share, shared=True)
                entry = SharedBrowserEntry(name=cmd.share, browser=browser)
                self._shared_browsers[cmd.share] = entry
                logger.info("Created Shared Browser entry browser=%s", cmd.share)
            entry.sessions.add(cmd.session)
            session = Session(name=cmd.session, browser=entry.browser, share=cmd.share)

        state = SessionState(session=session, timeout_s=cmd.params.timeout)
        self._sessions[cmd.session] = state
        logger.info(
            "Created Session state session=%s browser=%s shared=%s (timeout_s=%ss)",
            state.name,
            state.browser_id,
            state.share is not None,
            state.timeout_s,
        )
        return state

    async def _handle_open(self, cmd: OpenCommand) -> _CommandOutcome:
        while True:
            ns_error = self._validate_namespace(cmd)
            if ns_error is not None:
                return _CommandOutcome(error_response(cmd.id, ns_error))

            state = self._get_or_create_session(cmd)
            async with state.command_lock:
                if self._sessions.get(cmd.session) is not state:
                    continue

                ns_error = self._validate_namespace(cmd)
                if ns_error is not None:
                    return _CommandOutcome(error_response(cmd.id, ns_error))

                state.in_flight += 1
                state.last_activity = time.monotonic()
                try:
                    response = await execute_command(state.session, cmd)
                    if state.session.is_running:
                        self._ever_launched_browser = True
                        await self._inject_tab_changes(state, response)
                        return _CommandOutcome(response)

                    await self._cleanup_empty_session(state)
                    return _CommandOutcome(
                        response, self._maybe_shutdown_reason("last Browser closed")
                    )
                finally:
                    state.in_flight -= 1
                    state.last_activity = time.monotonic()

    async def _release_shared_browser(self, share: str, session_name: str) -> None:
        """Detach ``session_name`` and close the Shared Browser if 0 remain."""
        entry = self._shared_browsers.get(share)
        if entry is None:
            return
        entry.sessions.discard(session_name)
        if not entry.sessions:
            await entry.browser.close()
            if not entry.sessions and self._shared_browsers.get(share) is entry:
                _ = self._shared_browsers.pop(share, None)

    async def _cleanup_empty_session(self, state: SessionState) -> None:
        """Drop partial state for a Session that failed to acquire a Tab/Browser."""
        state.session.clear_local_state()
        if state.share is None:
            await state.session.browser.close()
        else:
            await self._release_shared_browser(state.share, state.name)

        if self._sessions.get(state.name) is state:
            _ = self._sessions.pop(state.name, None)

        logger.info(
            "Cleaned up non-running Session session=%s browser=%s shared=%s after open",
            state.name,
            state.browser_id,
            state.share is not None,
        )

    async def _handle_close(self, cmd: CloseCommand) -> _CommandOutcome:
        ns_error = self._validate_namespace(cmd)
        if ns_error is not None:
            return _CommandOutcome(error_response(cmd.id, ns_error))

        state = self._sessions.get(cmd.session)
        if state is None:
            logger.info("Close requested for inactive session=%s", cmd.session)
            return _CommandOutcome(ok_response(cmd.id, {"closed": True}))

        async with state.command_lock:
            if self._sessions.get(cmd.session) is not state:
                return _CommandOutcome(ok_response(cmd.id, {"closed": True}))

            state.in_flight += 1
            try:
                await self._teardown_session(state, reason="close")
            finally:
                state.in_flight -= 1

        return _CommandOutcome(
            ok_response(cmd.id, {"closed": True}),
            self._maybe_shutdown_reason("last Browser closed"),
        )

    async def _teardown_session(
        self,
        state: SessionState,
        *,
        reason: str,
        tabs_already_closed: bool = False,
    ) -> None:
        """Close a Session's Tabs, unregister it, and close Browser if 0 remain."""
        if state.share is None:
            state.session.clear_local_state()
            await state.session.browser.close()
            _ = self._sessions.pop(state.name, None)
            logger.info(
                "Closed Standalone Session session=%s browser=%s reason=%s "
                + "(remaining_sessions=%d)",
                state.name,
                state.browser_id,
                reason,
                len(self._sessions),
            )
            return

        entry = self._shared_browsers.get(state.share)
        has_peers = entry is not None and bool(entry.sessions - {state.name})
        if has_peers and not tabs_already_closed:
            await state.session.close_tabs()
        else:
            state.session.clear_local_state()

        await self._release_shared_browser(state.share, state.name)
        _ = self._sessions.pop(state.name, None)

        remaining_entry = self._shared_browsers.get(state.share)
        logger.info(
            "Closed Tenant Session session=%s on Shared Browser browser=%s "
            + "reason=%s (remaining_on_browser=%d, remaining_sessions=%d)",
            state.name,
            state.browser_id,
            reason,
            len(remaining_entry.sessions) if remaining_entry is not None else 0,
            len(self._sessions),
        )

    @staticmethod
    def _not_launched_error(cmd: SessionCommand) -> ErrorResponse:
        return error_response(
            cmd.id,
            f"Session '{cmd.session}' has no open Tab (not launched). "
            + "Send 'open' command first.",
        )

    async def _handle_session_command(self, cmd: SessionCommand) -> _CommandOutcome:
        ns_error = self._validate_namespace(cmd)
        if ns_error is not None:
            return _CommandOutcome(error_response(cmd.id, ns_error))

        state = self._sessions.get(cmd.session)
        if state is None:
            return _CommandOutcome(self._not_launched_error(cmd))

        async with state.command_lock:
            if (
                self._sessions.get(cmd.session) is not state
                or not state.session.has_tabs
            ):
                return _CommandOutcome(self._not_launched_error(cmd))

            state.in_flight += 1
            state.last_activity = time.monotonic()
            try:
                response = await execute_command(state.session, cmd)
                if not state.session.has_tabs:
                    await self._teardown_session(
                        state, reason="last tab closed", tabs_already_closed=True
                    )
                    return _CommandOutcome(
                        response, self._maybe_shutdown_reason("last Browser closed")
                    )

                await self._inject_tab_changes(state, response)
                return _CommandOutcome(response)
            finally:
                state.in_flight -= 1
                state.last_activity = time.monotonic()

    def _active_sessions(self) -> list[SessionInfo]:
        return [
            SessionInfo(
                name=state.name,
                browser=state.browser_id,
                shared=state.share is not None,
            )
            for state in sorted(self._sessions.values(), key=lambda s: s.name)
            if state.session.is_running
        ]

    async def _inject_tab_changes(
        self, state: SessionState, response: Response
    ) -> None:
        """Append this Session's owned Tab list when its owned Tab set changed."""
        if not isinstance(response, OkResponse) or not state.session.is_running:
            return
        try:
            pages = state.session.live_tabs()
        except RuntimeError:
            return
        sig = frozenset(id(p) for p in pages)
        if sig == state.last_tab_sig:
            return
        state.last_tab_sig = sig
        if response.data is None:
            response.data = ResponseData()
        if response.data.tabs is None:
            response.data.tabs = await state.session.get_tabs()

    async def _idle_watchdog(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(IDLE_CHECK_INTERVAL_S)
            now = time.monotonic()

            for state in list(self._sessions.values()):
                if (
                    state.in_flight == 0
                    and not state.command_lock.locked()
                    and now - state.last_activity > state.timeout_s
                ):
                    await self._reap_idle_session(state)

            if (
                not self._sessions
                and not self._shared_browsers
                and not self._ever_launched_browser
                and now - self._last_daemon_activity > self.default_timeout_s
            ):
                self._request_shutdown(
                    f"idle timeout ({self.default_timeout_s}s) with no Browser launched"
                )
                break

    async def _reap_idle_session(self, state: SessionState) -> None:
        async with state.command_lock:
            if self._sessions.get(state.name) is not state:
                return
            if state.in_flight > 0:
                return
            idle_for_s = time.monotonic() - state.last_activity
            if idle_for_s <= state.timeout_s:
                return

            logger.info(
                "Session idle timeout reached (%.1fs > %ss); "
                + "closing session=%s browser=%s shared=%s",
                idle_for_s,
                state.timeout_s,
                state.name,
                state.browser_id,
                state.share is not None,
            )
            await self._teardown_session(state, reason="idle timeout")

        shutdown_reason = self._maybe_shutdown_reason(
            "last Browser closed after idle timeout"
        )
        if shutdown_reason is not None:
            self._request_shutdown(shutdown_reason)

    async def _shutdown_all_sessions(self) -> None:
        browsers: dict[int, BrowserRuntime] = {}
        for state in list(self._sessions.values()):
            logger.info(
                "Closing session=%s browser=%s shared=%s during daemon shutdown",
                state.name,
                state.browser_id,
                state.share is not None,
            )
            state.session.clear_local_state()
            browsers[id(state.session.browser)] = state.session.browser

        for entry in list(self._shared_browsers.values()):
            browsers[id(entry.browser)] = entry.browser

        for browser in browsers.values():
            await browser.close()

        self._sessions.clear()
        self._shared_browsers.clear()

    def _maybe_shutdown_reason(self, reason: str) -> str | None:
        if (
            self._ever_launched_browser
            and not self._sessions
            and not self._shared_browsers
        ):
            return reason
        return None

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
