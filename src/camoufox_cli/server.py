"""Unix socket server for the camoufox-cli daemon."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import socket
import sys
import tempfile
import time

from .browser import BrowserManager
from .commands import execute
from .models import ErrorResponse, OkResponse, Response, ResponseData
from .protocol import parse_command, serialize_response

logger = logging.getLogger(__name__)

# Firefox's profile-in-use markers. `lock` is a symlink to "<ip>:+<pid>" that
# never resolves to a real path, and both files are meaningless outside the
# process that wrote them — a clone must start unlocked, so neither is copied.
PROFILE_LOCK_FILES: frozenset[str] = frozenset({"lock", ".parentlock"})
READ_CHUNK_SIZE: int = 4096
IDLE_CHECK_INTERVAL_SECONDS: float = 10.0


class DaemonServer:
    def __init__(
        self,
        session: str = "default",
        headless: bool = True,
        timeout: int = 1800,
        persistent: str | None = None,
        proxy: str | None = None,
        geoip: bool = True,
        locale: str | None = None,
        clone_from: str | None = None,
    ):
        self.session: str = session
        self.headless: bool = headless
        self.timeout: int = timeout  # idle timeout in seconds
        self.socket_path: str = f"/tmp/camoufox-cli-{session}.sock"
        self.pid_path: str = f"/tmp/camoufox-cli-{session}.pid"
        self._clone_from: str | None = clone_from
        self._ephemeral_dir: str | None = (
            tempfile.mkdtemp(prefix="camoufox-cli-clone-") if clone_from else None
        )
        self.manager: BrowserManager = BrowserManager(
            persistent=self._ephemeral_dir or persistent,
            proxy=proxy,
            geoip=geoip,
            locale=locale,
            session=session,
        )
        self._stop_event: asyncio.Event = asyncio.Event()
        self._command_lock: asyncio.Lock = asyncio.Lock()
        self._last_activity: float = time.monotonic()
        # Signature of the live tab set after the previous command, used to
        # inject the current tab list whenever the set of tabs changes.
        self._last_tab_sig: frozenset[int] | None = None

    def start(self, *, install_signals: bool = True) -> None:
        """Run the async daemon server until shutdown."""
        asyncio.run(self.serve(install_signals=install_signals))

    async def serve(self, *, install_signals: bool = True) -> None:
        """Bind the Unix socket, run the idle watchdog, and serve until stopped."""
        self._cleanup_stale()
        self._write_pid()

        self._stop_event = asyncio.Event()
        self._command_lock = asyncio.Lock()
        self._last_activity = time.monotonic()

        if self._clone_from is not None:
            await asyncio.to_thread(self._clone_profile)

        server = await asyncio.start_unix_server(
            self._handle_connection,
            path=self.socket_path,
            backlog=socket.SOMAXCONN,
        )
        logger.info(
            "Daemon listening on %s (backlog=%d, timeout=%ds)",
            self.socket_path,
            socket.SOMAXCONN,
            self.timeout,
        )

        loop = asyncio.get_running_loop()
        installed_signals = (
            self._install_signal_handlers(loop) if install_signals else ()
        )
        watchdog = asyncio.create_task(self._idle_watchdog())

        try:
            _ = await self._stop_event.wait()
        finally:
            self._remove_signal_handlers(loop, installed_signals)
            _ = watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog

            server.close()
            await server.wait_closed()
            await self._shutdown()

    def _clone_profile(self) -> None:
        """Copy the source persistent profile into the ephemeral dir so the
        session starts with the human's cookies/identity and writes nothing
        back."""
        if self._clone_from is None or self._ephemeral_dir is None:
            return
        # ponytail: copies the whole profile dir; if huge caches ever push the
        # copy past the client's socket-wait, exclude cache subdirs. Source is
        # read-only.
        #
        # symlinks=True copies links as links instead of resolving them: a
        # profile left behind by an unclean shutdown carries a dangling `lock`
        # symlink, and following it raised shutil.Error before the daemon ever
        # bound its socket — every clone of that profile died with the client
        # seeing only a connection reset.
        _ = shutil.copytree(
            self._clone_from,
            self._ephemeral_dir,
            symlinks=True,
            ignore=shutil.ignore_patterns(*PROFILE_LOCK_FILES),
            dirs_exist_ok=True,
        )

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
        self._last_activity = time.monotonic()

        try:
            line = await self._read_command_line(reader)
            if not line:
                logger.debug("Ignoring empty connection probe on %s", self.socket_path)
                return

            command = parse_command(line)
            action = command.get("action")
            cmd_id = command.get("id", "?")
            logger.info("Handling command %s (%s)", action, cmd_id)

            # Serialize command execution against the single BrowserManager so
            # concurrent clients queue cleanly without racing on launch/refs/tabs.
            async with self._command_lock:
                # The daemon's own launch mode (from --headed) decides headless,
                # not the client, so it's applied inside execute().
                response = await execute(self.manager, command, headless=self.headless)
                await self._inject_tab_changes(response)

            writer.write(serialize_response(response))
            await writer.drain()

            if isinstance(response, ErrorResponse):
                logger.warning(
                    "Command %s (%s) returned error: %s",
                    action,
                    cmd_id,
                    response.error,
                )

            if action == "close":
                self._request_shutdown("close command")
        except Exception as e:
            logger.warning("Connection error: %s", e, exc_info=True)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _inject_tab_changes(self, response: Response) -> None:
        """Append the current tab list to a response when the tab set changed.

        Tabs can appear or disappear as a side effect of any command (e.g. a
        click opening a popup), so the daemon tracks the live tab set and
        surfaces the full list whenever it differs from the previous command.
        """
        if not isinstance(response, OkResponse) or not self.manager.is_running:
            return
        try:
            pages = self.manager.get_context().pages
        except RuntimeError:
            return
        sig = frozenset(id(p) for p in pages)
        if sig == self._last_tab_sig:
            return
        self._last_tab_sig = sig
        if response.data is None:
            response.data = ResponseData()
        if response.data.tabs is None:
            response.data.tabs = await self.manager.get_tabs()

    async def _idle_watchdog(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(IDLE_CHECK_INTERVAL_SECONDS)
            if time.monotonic() - self._last_activity > self.timeout:
                self._request_shutdown(f"idle timeout ({self.timeout}s)")
                break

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

    async def _shutdown(self) -> None:
        logger.info("Shutting down daemon session=%s", self.session)

        await self.manager.close()
        if self._ephemeral_dir is not None:
            shutil.rmtree(self._ephemeral_dir, ignore_errors=True)
        self._cleanup_files()

        logger.info("Daemon session=%s shut down", self.session)

    def _cleanup_stale(self) -> None:
        """Remove stale socket file if no daemon is running."""
        if os.path.exists(self.socket_path):
            # Check if another daemon is using it
            if os.path.exists(self.pid_path):
                alive = False
                pid = None
                try:
                    with open(self.pid_path) as f:
                        pid = int(f.read().strip())
                    os.kill(pid, 0)
                    alive = True  # process exists and we can signal it
                except PermissionError:
                    alive = True  # process exists, owned by another user (EPERM)
                except (ProcessLookupError, ValueError):
                    pass  # stale pid or corrupt pid file, clean up
                if alive:
                    print(
                        f"[camoufox-cli] Daemon already running (pid {pid})",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            os.unlink(self.socket_path)

    def _write_pid(self) -> None:
        with open(self.pid_path, "w") as f:
            _ = f.write(str(os.getpid()))

    def _cleanup_files(self) -> None:
        for path in (self.socket_path, self.pid_path):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
