"""Daemon Session and Shared Browser registry, lifecycle, and idle reaping.

This module owns the live in-memory domain objects hosted by the daemon:
- Standalone Sessions (1 Session : 1 exclusive ``BrowserRuntime``)
- ``SharedBrowser`` entries (1 shared ``BrowserRuntime`` : N Tenant Sessions)
- ``HostedSession`` wrappers pairing each ``Session`` with its per-Session
  command serialization lock and event-driven ``IdleTimer``
- Explicit ``DaemonPhase`` transitions governing auto-shutdown once the last
  Browser closes or when startup idles out before any Browser launches.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from enum import Enum

from .browser import DEFAULT_BROWSER_LAUNCHER, BrowserLauncher, BrowserRuntime
from .commands import execute_command
from .models import (
    CloseCommand,
    Command,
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
from .observation import DEFAULT_SETTLE_CONFIG, SettleConfig
from .protocol import error_response, ok_response
from .session import Session

logger = logging.getLogger(__name__)


class DaemonPhase(Enum):
    """Explicit lifecycle phase governing when the daemon drains and exits."""

    AWAITING_FIRST_BROWSER = "awaiting_first_browser"
    ACTIVE = "active"
    DRAINED = "drained"


class IdleTimer:
    """One-shot ``loop.call_later`` timer with generation-token cancellation.

    Using a monotonically increasing generation counter prevents a subtle race
    where an already-scheduled callback reaches the event loop just as a new
    command acquires ``command_lock`` and calls ``cancel()``: the stale
    callback sees a generation mismatch and becomes a no-op.
    """

    def __init__(self, timeout_s: float, on_expire: Callable[[int], None]) -> None:
        self.timeout_s: float = timeout_s
        self._on_expire: Callable[[int], None] = on_expire
        self._handle: asyncio.TimerHandle | None = None
        self._generation: int = 0

    @property
    def generation(self) -> int:
        """Current timer generation token."""
        return self._generation

    def arm(self) -> int:
        """Schedule expiration ``timeout_s`` seconds from now, cancelling any prior."""
        self.cancel()
        self._generation += 1
        gen = self._generation
        loop = asyncio.get_running_loop()
        self._handle = loop.call_later(self.timeout_s, self._fire, gen)
        return gen

    def cancel(self) -> None:
        """Invalidate any scheduled expiration and cancel its timer handle."""
        self._generation += 1
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _fire(self, expected_gen: int) -> None:
        self._handle = None
        if expected_gen == self._generation:
            self._on_expire(expected_gen)


@dataclass
class HostedSession:
    """Per-Session state hosted inside the daemon registry.

    Owns its execution lock and idle timer so commands on the same Session
    never race with each other or with idle reaping, while allowing commands
    across different Sessions (including peers on one Shared Browser) to run
    concurrently.
    """

    session: Session
    timeout_s: float
    on_idle: Callable[[HostedSession, int], None]
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idle_timer: IdleTimer = field(init=False)

    def __post_init__(self) -> None:
        self.idle_timer = IdleTimer(
            self.timeout_s, lambda expected_gen: self.on_idle(self, expected_gen)
        )

    @property
    def name(self) -> str:
        """Session identifier."""
        return self.session.name

    @property
    def browser_id(self) -> str:
        """Identifier of this Session's backing Browser."""
        return self.session.browser_id

    @property
    def share(self) -> str | None:
        """Shared Browser name if this is a Tenant Session, else ``None``."""
        return self.session.share


@dataclass
class SharedBrowser:
    """Active or launching Shared Browser and its attached Tenant Sessions."""

    name: str
    browser: BrowserRuntime
    tenants: dict[str, HostedSession] = field(default_factory=dict)


async def _inject_tab_changes(session: Session, response: Response) -> None:
    """Attach updated owned Tab metadata when the Session's Tab set changed.

    Always advances the Session's Tab signature on successful commands (even
    when the handler already populated ``response.data.tabs``, such as ``tabs``
    or ``new-tab``) so subsequent commands only emit diffs.
    """
    if not isinstance(response, OkResponse):
        return

    changed_tabs = await session.tabs_if_changed()
    if changed_tabs is None:
        return

    if response.data is None:
        response.data = ResponseData()
    if response.data.tabs is None:
        response.data.tabs = changed_tabs


class SessionRegistry:
    """Registry managing Sessions, Shared Browsers, namespaces, and idle reaping."""

    def __init__(
        self,
        *,
        default_timeout_s: float,
        on_shutdown: Callable[[str], None],
        browser_launcher: BrowserLauncher | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
    ) -> None:
        self.default_timeout_s: float = default_timeout_s
        self._on_shutdown: Callable[[str], None] = on_shutdown
        self._browser_launcher: BrowserLauncher = (
            browser_launcher
            if browser_launcher is not None
            else DEFAULT_BROWSER_LAUNCHER
        )
        self._settle_config: SettleConfig = settle_config
        self._sessions: dict[str, HostedSession] = {}
        self._shared_browsers: dict[str, SharedBrowser] = {}
        self._phase: DaemonPhase = DaemonPhase.AWAITING_FIRST_BROWSER
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._startup_timer: IdleTimer = IdleTimer(
            default_timeout_s, self._on_startup_idle_expired
        )
        self._started: bool = False

    def start(self) -> None:
        """Arm the initial startup-idle timer once the socket begins serving."""
        self._started = True
        self._phase = DaemonPhase.AWAITING_FIRST_BROWSER
        _ = self._startup_timer.arm()

    def note_activity(self) -> None:
        """Reset startup idle countdown while waiting for the first Browser."""
        if (
            self._started
            and self._phase is DaemonPhase.AWAITING_FIRST_BROWSER
            and not self._sessions
            and not self._shared_browsers
        ):
            _ = self._startup_timer.arm()

    async def dispatch(self, cmd: Command) -> Response:
        """Route a validated protocol command to the appropriate lifecycle handler."""
        logger.info(
            "Handling command %s (%s) session=%s share=%s",
            cmd.action,
            cmd.id,
            cmd.session if isinstance(cmd, SessionCommandBase) else "-",
            cmd.share if isinstance(cmd, SessionCommandBase) else None,
        )

        if isinstance(cmd, SessionsCommand):
            return ok_response(cmd.id, ResponseData(sessions=self.active_sessions()))
        if isinstance(cmd, InstallCommand):
            return error_response(cmd.id, f"Unknown action: {cmd.action}")
        if isinstance(cmd, OpenCommand):
            return await self._handle_open(cmd)
        if isinstance(cmd, CloseCommand):
            return await self._handle_close(cmd)
        return await self._handle_session_command(cmd)

    def active_sessions(self) -> list[SessionInfo]:
        """Return sorted metadata for all Sessions with a running Browser/Tab."""
        return [
            SessionInfo(
                name=hosted.name,
                browser=hosted.browser_id,
                shared=hosted.share is not None,
            )
            for hosted in sorted(self._sessions.values(), key=lambda s: s.name)
            if hosted.session.is_running
        ]

    async def shutdown_all(self) -> None:
        """Cancel idle timers/reap tasks and close all remaining Browsers."""
        self._started = False
        self._startup_timer.cancel()

        tasks = list(self._background_tasks)
        for task in tasks:
            _ = task.cancel()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

        for hosted in list(self._sessions.values()):
            hosted.idle_timer.cancel()
            logger.info(
                "Closing session=%s browser=%s shared=%s during daemon shutdown",
                hosted.name,
                hosted.browser_id,
                hosted.share is not None,
            )
            hosted.session.clear_local_state()
            if hosted.share is None:
                await hosted.session.browser.close()

        for entry in list(self._shared_browsers.values()):
            await entry.browser.close()

        self._sessions.clear()
        self._shared_browsers.clear()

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

    def _get_or_create_session(self, cmd: OpenCommand) -> HostedSession:
        """Return an existing ``HostedSession`` or register a new one."""
        hosted = self._sessions.get(cmd.session)
        if hosted is not None:
            return hosted

        if cmd.share is None:
            browser = BrowserRuntime(
                browser_id=cmd.session,
                shared=False,
                browser_launcher=self._browser_launcher,
            )
            entry: SharedBrowser | None = None
        else:
            entry = self._shared_browsers.get(cmd.share)
            if entry is None:
                browser = BrowserRuntime(
                    browser_id=cmd.share,
                    shared=True,
                    browser_launcher=self._browser_launcher,
                )
                entry = SharedBrowser(name=cmd.share, browser=browser)
                self._shared_browsers[cmd.share] = entry
                logger.info("Created Shared Browser entry browser=%s", cmd.share)
            else:
                browser = entry.browser

        session = Session(
            name=cmd.session,
            browser=browser,
            share=cmd.share,
            settle_config=self._settle_config,
            on_last_tab_closed=self._on_session_last_tab_closed,
        )

        hosted = HostedSession(
            session=session,
            timeout_s=cmd.params.timeout,
            on_idle=self._schedule_reap,
        )
        self._sessions[cmd.session] = hosted
        if entry is not None:
            entry.tenants[cmd.session] = hosted

        logger.info(
            "Created Session state session=%s browser=%s shared=%s (timeout_s=%ss)",
            hosted.name,
            hosted.browser_id,
            hosted.share is not None,
            hosted.timeout_s,
        )
        return hosted

    async def _handle_open(self, cmd: OpenCommand) -> Response:
        """Acquire or attach a Tab/Browser for ``cmd.session`` under lock."""
        while True:
            ns_error = self._validate_namespace(cmd)
            if ns_error is not None:
                return error_response(cmd.id, ns_error)

            hosted = self._get_or_create_session(cmd)
            async with hosted.command_lock:
                # Another coroutine may have torn down or replaced this entry
                # while we awaited command_lock; loop to re-register cleanly.
                if self._sessions.get(cmd.session) is not hosted:
                    continue

                ns_error = self._validate_namespace(cmd)
                if ns_error is not None:
                    return error_response(cmd.id, ns_error)

                return await self._execute_locked_open(hosted, cmd)

    async def _execute_locked_open(
        self, hosted: HostedSession, cmd: OpenCommand
    ) -> Response:
        """Run ``open`` under ``hosted.command_lock`` and manage activation/rollback."""
        hosted.idle_timer.cancel()
        try:
            response = await execute_command(hosted.session, cmd)
            if hosted.session.is_running:
                self._mark_browser_active()
                await _inject_tab_changes(hosted.session, response)
                return response

            await self._cleanup_empty_session(hosted)
            self._maybe_drain("last Browser closed")
            return response
        finally:
            if self._sessions.get(hosted.name) is hosted:
                _ = hosted.idle_timer.arm()

    async def _handle_close(self, cmd: CloseCommand) -> Response:
        """Close ``cmd.session`` (and its Browser if Standalone or last Tenant)."""
        ns_error = self._validate_namespace(cmd)
        if ns_error is not None:
            return error_response(cmd.id, ns_error)

        hosted = self._sessions.get(cmd.session)
        if hosted is None:
            logger.info("Close requested for inactive session=%s", cmd.session)
            return ok_response(cmd.id, {"closed": True})

        async with hosted.command_lock:
            if self._sessions.get(cmd.session) is not hosted:
                return ok_response(cmd.id, {"closed": True})

            hosted.idle_timer.cancel()
            await self._teardown_session(hosted, reason="close")

        self._maybe_drain("last Browser closed")
        return ok_response(cmd.id, {"closed": True})

    async def _handle_session_command(self, cmd: SessionCommand) -> Response:
        """Execute an action on an active Session under its per-Session lock."""
        ns_error = self._validate_namespace(cmd)
        if ns_error is not None:
            return error_response(cmd.id, ns_error)

        hosted = self._sessions.get(cmd.session)
        if hosted is None:
            return _not_launched_error(cmd)

        async with hosted.command_lock:
            if (
                self._sessions.get(cmd.session) is not hosted
                or not hosted.session.has_tabs
            ):
                return _not_launched_error(cmd)

            hosted.idle_timer.cancel()
            try:
                response = await execute_command(hosted.session, cmd)
                if not hosted.session.has_tabs:
                    await self._teardown_session(
                        hosted, reason="last tab closed", tabs_already_closed=True
                    )
                    self._maybe_drain("last Browser closed")
                    return response

                await _inject_tab_changes(hosted.session, response)
                return response
            finally:
                if self._sessions.get(hosted.name) is hosted:
                    _ = hosted.idle_timer.arm()

    async def _release_shared_browser(self, share: str, session_name: str) -> None:
        """Detach ``session_name`` and close the Shared Browser if 0 Tenants remain.

        Ordering invariant: the ``SharedBrowser`` entry stays reserved in
        ``_shared_browsers`` across ``await entry.browser.close()`` so a
        concurrent ``open`` targeting the same ``--share`` awaits the same
        ``BrowserRuntime._launch_lock`` instead of spawning a duplicate Browser.
        """
        entry = self._shared_browsers.get(share)
        if entry is None:
            return

        _ = entry.tenants.pop(session_name, None)
        if not entry.tenants:
            await entry.browser.close()
            if not entry.tenants and self._shared_browsers.get(share) is entry:
                _ = self._shared_browsers.pop(share, None)

    async def _cleanup_empty_session(self, hosted: HostedSession) -> None:
        """Drop partial state for a Session that failed to acquire a Tab/Browser."""
        hosted.idle_timer.cancel()
        hosted.session.clear_local_state()
        if hosted.share is None:
            await hosted.session.browser.close()
        else:
            await self._release_shared_browser(hosted.share, hosted.name)

        if self._sessions.get(hosted.name) is hosted:
            _ = self._sessions.pop(hosted.name, None)

        logger.info(
            "Cleaned up non-running Session session=%s browser=%s shared=%s after open",
            hosted.name,
            hosted.browser_id,
            hosted.share is not None,
        )

    async def _teardown_session(
        self,
        hosted: HostedSession,
        *,
        reason: str,
        tabs_already_closed: bool = False,
    ) -> None:
        """Close a Session's Tabs, unregister it, and close its Browser if 0 remain."""
        hosted.idle_timer.cancel()

        if hosted.share is None:
            hosted.session.clear_local_state()
            await hosted.session.browser.close()
            _ = self._sessions.pop(hosted.name, None)
            logger.info(
                "Closed Standalone Session session=%s browser=%s reason=%s "
                + "(remaining_sessions=%d)",
                hosted.name,
                hosted.browser_id,
                reason,
                len(self._sessions),
            )
            return

        entry = self._shared_browsers.get(hosted.share)
        has_peers = entry is not None and any(k != hosted.name for k in entry.tenants)
        if has_peers and not tabs_already_closed:
            await hosted.session.close_tabs()
        else:
            hosted.session.clear_local_state()

        await self._release_shared_browser(hosted.share, hosted.name)
        _ = self._sessions.pop(hosted.name, None)

        remaining_entry = self._shared_browsers.get(hosted.share)
        logger.info(
            "Closed Tenant Session session=%s on Shared Browser browser=%s "
            + "reason=%s (remaining_on_browser=%d, remaining_sessions=%d)",
            hosted.name,
            hosted.browser_id,
            reason,
            len(remaining_entry.tenants) if remaining_entry is not None else 0,
            len(self._sessions),
        )

    def _spawn_background_task(self, coro: Coroutine[object, object, None]) -> None:
        """Track an async lifecycle task so daemon shutdown cancels it cleanly."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _on_session_last_tab_closed(self, session: Session) -> None:
        """Schedule teardown when a Session's last Tab closes externally."""
        hosted = self._sessions.get(session.name)
        if hosted is None or hosted.session is not session:
            return

        self._spawn_background_task(self._teardown_after_external_close(hosted))

    async def _teardown_after_external_close(self, hosted: HostedSession) -> None:
        """Unregister a Session whose last Tab closed externally and drain if empty."""
        async with hosted.command_lock:
            if self._sessions.get(hosted.name) is not hosted or hosted.session.has_tabs:
                return

            logger.info(
                "Unregistering session=%s browser=%s shared=%s "
                + "after last Tab closed externally",
                hosted.name,
                hosted.browser_id,
                hosted.share is not None,
            )
            await self._teardown_session(
                hosted,
                reason="last tab closed externally",
                tabs_already_closed=True,
            )

        self._maybe_drain("last Browser closed after external Tab close")

    def _schedule_reap(self, hosted: HostedSession, expected_gen: int) -> None:
        """Spawn the async idle-reap task from a synchronous ``IdleTimer`` callback."""
        self._spawn_background_task(self._reap_idle_session(hosted, expected_gen))

    async def _reap_idle_session(
        self, hosted: HostedSession, expected_gen: int
    ) -> None:
        """Close an idle Session if its generation token still matches under lock."""
        async with hosted.command_lock:
            if (
                self._sessions.get(hosted.name) is not hosted
                or hosted.idle_timer.generation != expected_gen
            ):
                return

            logger.info(
                "Session idle timeout reached (%ss); "
                + "closing session=%s browser=%s shared=%s",
                hosted.timeout_s,
                hosted.name,
                hosted.browser_id,
                hosted.share is not None,
            )
            await self._teardown_session(hosted, reason="idle timeout")

        self._maybe_drain("last Browser closed after idle timeout")

    def _mark_browser_active(self) -> None:
        """Transition daemon phase to ``ACTIVE`` once the first Browser runs."""
        if self._phase is DaemonPhase.AWAITING_FIRST_BROWSER:
            self._phase = DaemonPhase.ACTIVE
            self._startup_timer.cancel()

    def _on_startup_idle_expired(self, expected_gen: int) -> None:
        """Shut down if startup idle elapsed before any Browser ever launched."""
        del expected_gen
        if (
            self._phase is DaemonPhase.AWAITING_FIRST_BROWSER
            and not self._sessions
            and not self._shared_browsers
        ):
            self._phase = DaemonPhase.DRAINED
            self._on_shutdown(
                f"idle timeout ({self.default_timeout_s}s) with no Browser launched"
            )

    def _maybe_drain(self, reason: str) -> None:
        """Trigger daemon shutdown once the last Browser closes in ``ACTIVE`` phase."""
        if self._sessions or self._shared_browsers:
            return

        if self._phase is DaemonPhase.ACTIVE:
            self._phase = DaemonPhase.DRAINED
            self._on_shutdown(reason)
        elif self._phase is DaemonPhase.AWAITING_FIRST_BROWSER and self._started:
            _ = self._startup_timer.arm()


def _not_launched_error(cmd: SessionCommand) -> ErrorResponse:
    """Build the error returned when a Session command arrives before ``open``."""
    return error_response(
        cmd.id,
        f"Session '{cmd.session}' has no open Tab (not launched). "
        + "Send 'open' command first.",
    )
