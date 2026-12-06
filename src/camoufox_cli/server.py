"""Single async Unix socket server for the camoufox-cli daemon.

Handles socket transport, newline-delimited JSON protocol parsing, signal
registration, and teardown orchestration via ``contextlib.AsyncExitStack``.
Runtime file ownership lives in ``foundation.runtime_guard``; Session and
Shared Browser lifecycle live in ``registry``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Generator

from .browser import BrowserLauncher
from .commands import parse_command_model
from .foundation.runtime_guard import (
    DaemonAlreadyRunningError,
    DaemonRuntimeGuard,
)
from .models import ErrorResponse, Response
from .observation import DEFAULT_SETTLE_CONFIG, SettleConfig
from .protocol import error_response, parse_command, serialize_response
from .registry import SessionRegistry
from .types import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_RUNTIME_DIR,
    RuntimePaths,
    resolve_runtime_paths,
)

logger = logging.getLogger(__name__)


async def _close_unix_server(server: asyncio.Server) -> None:
    """Stop accepting new connections and wait for active handlers to finish."""
    server.close()
    await server.wait_closed()


class DaemonServer:
    """Single async daemon hosting Standalone and Tenant Sessions over Unix sockets."""

    def __init__(
        self,
        *,
        runtime_dir: str = DEFAULT_RUNTIME_DIR,
        default_timeout_s: float = DEFAULT_IDLE_TIMEOUT,
        browser_launcher: BrowserLauncher | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
    ) -> None:
        self.paths: RuntimePaths = resolve_runtime_paths(runtime_dir)
        self.default_timeout_s: float = default_timeout_s
        self._stop_event: asyncio.Event = asyncio.Event()
        self.registry: SessionRegistry = SessionRegistry(
            default_timeout_s=default_timeout_s,
            on_shutdown=self._request_shutdown,
            browser_launcher=browser_launcher,
            settle_config=settle_config,
        )

    @property
    def socket_path(self) -> str:
        """Unix domain socket path for client connections."""
        return self.paths.socket_path

    @property
    def pid_path(self) -> str:
        """PID file path written by the lock-owning daemon."""
        return self.paths.pid_path

    @property
    def lock_path(self) -> str:
        """Lock file path serializing single-daemon startup."""
        return self.paths.lock_path

    def start(self, *, install_signals: bool = True) -> None:
        """Run the async daemon server synchronously until shutdown."""
        _ = asyncio.run(self.serve(install_signals=install_signals))

    async def serve(self, *, install_signals: bool = True) -> bool:
        """Claim runtime guard, bind socket, and serve until shutdown.

        Returns ``False`` without touching winner files when another daemon
        already holds the runtime lock.
        """
        self._stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        # AsyncExitStack guarantees strict LIFO teardown while the lock stays
        # held: remove signals -> close socket & drain -> shut down Browsers
        # -> unlink owned .sock/.pid and release .lock.
        async with contextlib.AsyncExitStack() as stack:
            guard = DaemonRuntimeGuard(self.paths)
            try:
                _ = stack.enter_context(guard)
            except DaemonAlreadyRunningError:
                return False

            _ = stack.push_async_callback(self.registry.shutdown_all)
            server = await guard.bind_unix_server(self._handle_connection)
            _ = stack.push_async_callback(_close_unix_server, server)
            if install_signals:
                _ = stack.enter_context(self._signal_handlers(loop))

            self.registry.start()
            _ = await self._stop_event.wait()

        logger.info("Daemon shut down (pid=%d)", os.getpid())
        return True

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Read one newline-delimited command request, dispatch it, and reply."""
        self.registry.note_activity()

        try:
            response = await self._read_and_dispatch(reader)
            if response is None:
                return

            writer.write(serialize_response(response))
            await writer.drain()

            if isinstance(response, ErrorResponse):
                logger.warning(
                    "Command (%s) returned error: %s",
                    response.id,
                    response.error,
                )
        except Exception as e:
            logger.warning("Connection error: %s", e, exc_info=True)
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _read_and_dispatch(self, reader: asyncio.StreamReader) -> Response | None:
        """Read one command line, returning ``None`` for empty connection probes."""
        try:
            raw_line = await reader.readline()
        except ValueError as e:
            return error_response("?", f"Invalid request frame: {e}")

        line = raw_line.decode("utf-8").strip()
        if not line:
            logger.debug(
                "Ignoring empty connection probe on %s", self.paths.socket_path
            )
            return None

        return await self._process_line(line)

    async def _process_line(self, line: str) -> Response:
        """Parse raw JSON text, validate the command model, and dispatch to registry."""
        try:
            raw = parse_command(line)
        except ValueError as e:
            return error_response("?", f"Invalid JSON: {e}")

        parsed = parse_command_model(raw)
        if isinstance(parsed, ErrorResponse):
            return parsed

        return await self.registry.dispatch(parsed)

    @contextlib.contextmanager
    def _signal_handlers(self, loop: asyncio.AbstractEventLoop) -> Generator[None]:
        """Install SIGTERM/SIGINT shutdown handlers for the lifetime of ``serve()``."""
        handled = (signal.SIGTERM, signal.SIGINT)
        for sig in handled:
            loop.add_signal_handler(sig, self._request_shutdown, f"signal {sig.name}")

        try:
            yield
        finally:
            for sig in handled:
                _ = loop.remove_signal_handler(sig)

    def _request_shutdown(self, reason: str) -> None:
        """Idempotently trigger server shutdown and log the initiating reason."""
        if not self._stop_event.is_set():
            logger.info("Shutdown requested (%s)", reason)
            self._stop_event.set()
