import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import cast

import pytest
from playwright.async_api import BrowserContext, Page

import camoufox_cli.commands as commands_mod
import camoufox_cli.registry as registry_mod
from camoufox_cli.browser import BrowserRuntime
from camoufox_cli.foundation.runtime_guard import (
    DaemonAlreadyRunningError,
    DaemonRuntimeGuard,
)
from camoufox_cli.launch_config import (
    FLAG_CLONE_FROM,
    FLAG_HEADED,
    FLAG_LOCALE,
    FLAG_NO_GEOIP,
    FLAG_PERSISTENT,
    FLAG_PROXY,
    BrowserLaunchConfig,
    LaunchConfigConflictError,
)
from camoufox_cli.models import (
    CloseCommand,
    Command,
    ErrorResponse,
    OkResponse,
    OpenCommand,
    Response,
    ResponseData,
    SessionInfo,
    response_adapter,
)
from camoufox_cli.protocol import error_response, ok_response
from camoufox_cli.registry import IdleTimer, _inject_tab_changes
from camoufox_cli.server import DaemonServer
from camoufox_cli.session import Session
from camoufox_cli.types import Tab, resolve_runtime_paths


class _StubPage:
    def __init__(self, url: str = "https://x", title: str = "T") -> None:
        self.url: str = url
        self._title: str = title

    def on(self, event: str, fn: object) -> None:
        del event, fn

    def remove_listener(self, event: str, fn: object) -> None:
        del event, fn

    async def title(self) -> str:
        return self._title


class _StubContext:
    def __init__(self, pages: list[object]) -> None:
        self.pages: list[object] = pages


class _StubBrowser:
    def __init__(self, running: bool) -> None:
        self.is_running: bool = running


class FakeSession:
    def __init__(
        self,
        name: str,
        pages: list[object],
        tabs: list[Tab],
        *,
        browser_id: str | None = None,
        share: str | None = None,
        running: bool = True,
    ) -> None:
        self.name: str = name
        self.browser_id: str = browser_id or share or name
        self.share: str | None = share
        self._pages: list[object] = pages
        self._tabs: list[Tab] = tabs
        self._running: bool = running
        self._last_tab_sig: frozenset[int] | None = None
        self.browser: _StubBrowser = _StubBrowser(running)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def has_tabs(self) -> bool:
        return self._running and bool(self._pages)

    def live_tabs(self) -> list[object]:
        if not self._running:
            return []
        return list(self._pages)

    async def get_tabs(self) -> list[Tab]:
        return self._tabs

    async def tabs_if_changed(self) -> list[Tab] | None:
        if not self.is_running:
            return None
        sig = frozenset(id(p) for p in self.live_tabs())
        if sig == self._last_tab_sig:
            return None
        self._last_tab_sig = sig
        return await self.get_tabs()


def _as_session(session: FakeSession) -> Session:
    return cast(Session, cast(object, session))


def _ok(data: dict[str, object] | None = None) -> OkResponse:
    return OkResponse(
        id="r1", data=ResponseData.model_validate(data) if data is not None else None
    )


def _tab(index: int, active: bool, url: str = "https://x", title: str = "T") -> Tab:
    return {"index": index, "url": url, "title": title, "active": active}


class TestInjectTabChanges:
    async def test_injects_tab_list_when_set_changes(self):
        pages = [object(), object()]
        tabs = [_tab(0, True), _tab(1, False)]
        session = _as_session(FakeSession("s1", pages, tabs))

        resp = _ok()
        await _inject_tab_changes(session, resp)

        assert resp.data is not None
        assert resp.data.tabs == tabs

    async def test_does_not_reinject_when_set_unchanged(self):
        pages = [object(), object()]
        session = _as_session(FakeSession("s1", pages, [_tab(0, True)]))

        first = _ok()
        await _inject_tab_changes(session, first)
        assert first.data is not None and first.data.tabs is not None

        second = _ok()
        await _inject_tab_changes(session, second)
        assert second.data is None or second.data.tabs is None

    async def test_tracks_sessions_independently(self):
        s1 = _as_session(FakeSession("s1", [object()], [_tab(0, True, "https://1")]))
        s2 = _as_session(FakeSession("s2", [object()], [_tab(0, True, "https://2")]))

        r1 = _ok()
        r2 = _ok()
        await _inject_tab_changes(s1, r1)
        await _inject_tab_changes(s2, r2)

        assert r1.data is not None and r1.data.tabs is not None
        assert r2.data is not None and r2.data.tabs is not None
        assert r1.data.tabs[0]["url"] == "https://1"
        assert r2.data.tabs[0]["url"] == "https://2"

    async def test_shared_browser_session_only_injects_owned_tabs(self):
        p1, p2 = _StubPage("https://w1", "W1"), _StubPage("https://w2", "W2")
        runtime = BrowserRuntime(browser_id="pool", shared=True)
        runtime._camoufox = object()  # pyright: ignore[reportAttributeAccessIssue]
        runtime._context = cast(BrowserContext, cast(object, _StubContext([p1, p2])))

        s1 = Session(name="w1", browser=runtime, share="pool")
        _ = s1._attach_tab(cast(Page, cast(object, p1)))
        s1._active_tab = cast(Page, cast(object, p1))
        s2 = Session(name="w2", browser=runtime, share="pool")
        _ = s2._attach_tab(cast(Page, cast(object, p2)))
        s2._active_tab = cast(Page, cast(object, p2))

        r1, r2 = _ok(), _ok()
        await _inject_tab_changes(s1, r1)
        await _inject_tab_changes(s2, r2)

        assert r1.data is not None and r1.data.tabs == [
            _tab(0, True, "https://w1", "W1")
        ]
        assert r2.data is not None and r2.data.tabs == [
            _tab(0, True, "https://w2", "W2")
        ]

        # Opening a second tab in w1 does NOT trigger tab-change injection in w2.
        p1b = _StubPage("https://w1b", "W1b")
        cast(_StubContext, cast(object, runtime.get_context())).pages.append(p1b)
        _ = s1._attach_tab(cast(Page, cast(object, p1b)))

        r2_next = _ok()
        await _inject_tab_changes(s2, r2_next)
        assert r2_next.data is None or r2_next.data.tabs is None

    async def test_skips_when_browser_not_running(self):
        session = _as_session(FakeSession("s1", [], [], running=False))

        resp = _ok()
        await _inject_tab_changes(session, resp)

        assert resp.data is None or resp.data.tabs is None

    async def test_skips_on_failed_response(self):
        session = _as_session(FakeSession("s1", [object()], [_tab(0, True)]))

        resp = ErrorResponse(id="r1", error="boom")
        await _inject_tab_changes(session, resp)

        assert isinstance(resp, ErrorResponse)

    async def test_does_not_overwrite_handler_tab_list(self):
        """A tab command already carries its own list; injection must not clobber it."""
        pages = [object()]
        handler_tabs = [_tab(0, True, url="https://handler")]
        session = _as_session(FakeSession("s1", pages, [_tab(0, False)]))

        resp = _ok({"tabs": handler_tabs})
        await _inject_tab_changes(session, resp)

        assert resp.data is not None
        assert resp.data.tabs == handler_tabs


async def _send_async_command(
    sock_path: str, cmd: dict[str, object]
) -> OkResponse | ErrorResponse:
    reader, writer = await asyncio.open_unix_connection(sock_path)
    try:
        writer.write((json.dumps(cmd) + "\n").encode("utf-8"))
        await writer.drain()
        data = await reader.readuntil(b"\n")
        return response_adapter.validate_json(data.decode("utf-8").strip())
    finally:
        writer.close()
        await writer.wait_closed()


def _tmp_server(tmp_path: Path, *, timeout_s: float = 60.0) -> DaemonServer:
    return DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=timeout_s)


async def _wait_for_socket(sock_path: str) -> None:
    for _ in range(100):
        if os.path.exists(sock_path):
            return
        await asyncio.sleep(0.01)
    raise TimeoutError(f"Socket {sock_path} did not appear")


class _FakeLocator:
    async def aria_snapshot(self, *, mode: str = "default") -> str:
        del mode
        return '- heading "Hi" [ref=e1]'


class _FakePage:
    def __init__(self, context: "_FakeContext") -> None:
        self._context: _FakeContext = context
        self.url: str = "https://example.com"
        self.closed: bool = False
        self._listeners: dict[str, list[Callable[[Page], object]]] = {}

    def on(self, event: str, fn: Callable[[Page], object]) -> None:
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Callable[[Page], object]) -> None:
        listeners = self._listeners.get(event)
        if listeners and fn in listeners:
            listeners.remove(fn)

    def emit_popup(self, url: str = "https://popup.test") -> "_FakePage":
        popup = _FakePage(self._context)
        popup.url = url
        self._context.pages.append(popup)
        for fn in list(self._listeners.get("popup", [])):
            _ = fn(cast(Page, cast(object, popup)))
        return popup

    def close_externally(self) -> None:
        self.closed = True
        if self in self._context.pages:
            self._context.pages.remove(self)
        for fn in list(self._listeners.get("close", [])):
            _ = fn(cast(Page, cast(object, self)))

    async def goto(self, url: str, *, wait_until: str = "load") -> None:
        del wait_until
        self.url = url

    async def title(self) -> str:
        return f"Title:{self.url}"

    async def bring_to_front(self) -> None:
        pass

    async def close(self) -> None:
        self.close_externally()

    async def evaluate(self, js: str, arg: object = None) -> object:
        del js
        if isinstance(arg, list):
            return "doc1"
        return None

    async def wait_for_timeout(self, ms: float) -> None:
        await asyncio.sleep(ms / 1000.0)

    def locator(self, selector: str) -> _FakeLocator:
        del selector
        return _FakeLocator()


class _FakeContext:
    def __init__(self) -> None:
        self.pages: list[_FakePage] = []

    async def new_page(self) -> _FakePage:
        page = _FakePage(self)
        self.pages.append(page)
        return page


def _install_fake_browser_ops(
    monkeypatch: pytest.MonkeyPatch,
    *,
    launch_configs: dict[str, BrowserLaunchConfig] | None = None,
    blocked_launch_browsers: set[str] | None = None,
    fail_once_browsers: set[str] | None = None,
    slow_action_delay: float = 0.0,
    slow_session: str | None = None,
    active_counter: dict[str, int] | None = None,
    max_concurrent_by_session: dict[str, int] | None = None,
    launch_counts: dict[str, int] | None = None,
    browser_closes: dict[str, int] | None = None,
    contexts_by_browser: dict[str, _FakeContext] | None = None,
    pages_by_session: dict[str, list[_FakePage]] | None = None,
) -> None:
    """Patch BrowserRuntime launch/close and command execution for unit tests."""

    async def _fake_launch_unlocked(
        self: BrowserRuntime,
        config: BrowserLaunchConfig,
    ) -> Page:
        if launch_counts is not None:
            launch_counts[self.browser_id] = launch_counts.get(self.browser_id, 0) + 1
        if fail_once_browsers and self.browser_id in fail_once_browsers:
            fail_once_browsers.remove(self.browser_id)
            raise RuntimeError(f"Simulated launch failure for {self.browser_id}")
        if blocked_launch_browsers and self.browser_id in blocked_launch_browsers:
            await asyncio.sleep(0.05)

        ctx = _FakeContext()
        page = await ctx.new_page()
        self._camoufox = object()  # pyright: ignore[reportAttributeAccessIssue]
        self._context = cast(BrowserContext, cast(object, ctx))
        self._launch_config = config
        if launch_configs is not None:
            launch_configs[self.browser_id] = config
        if contexts_by_browser is not None:
            contexts_by_browser[self.browser_id] = ctx
        return cast(Page, cast(object, page))

    async def _fake_close(self: BrowserRuntime) -> None:
        async with self._launch_lock:
            was_running = self._camoufox is not None
            self._camoufox = None
            self._context = None
            self._launch_config = None
            if was_running and browser_closes is not None:
                browser_closes[self.browser_id] = (
                    browser_closes.get(self.browser_id, 0) + 1
                )

    monkeypatch.setattr(BrowserRuntime, "_launch_unlocked", _fake_launch_unlocked)
    monkeypatch.setattr(BrowserRuntime, "close", _fake_close)

    orig_execute = commands_mod.execute_command

    async def _spy_execute(session: Session, command: Command) -> Response:
        sess = session.name
        if active_counter is not None and max_concurrent_by_session is not None:
            active_counter[sess] = active_counter.get(sess, 0) + 1
            max_concurrent_by_session[sess] = max(
                max_concurrent_by_session.get(sess, 0), active_counter[sess]
            )
        try:
            if isinstance(command, OpenCommand):
                if not command.params.url:
                    return error_response(command.id, "Missing 'url' parameter")
                try:
                    page = await session.ensure_tab(
                        config=command.params.launch_config()
                    )
                except LaunchConfigConflictError as e:
                    return error_response(command.id, str(e))
                if pages_by_session is not None:
                    pages_by_session.setdefault(sess, []).append(
                        cast(_FakePage, cast(object, page))
                    )
                _ = await page.goto(command.params.url)
                session.push_history(page.url)
                return ok_response(
                    command.id, {"url": page.url, "title": await page.title()}
                )
            if isinstance(command, CloseCommand):
                await session.close()
                return ok_response(command.id, {"closed": True})
            if (
                slow_action_delay > 0
                and slow_session is not None
                and sess == slow_session
            ):
                await asyncio.sleep(slow_action_delay)
            return await orig_execute(session, command)
        except Exception as e:
            return error_response(command.id, str(e))
        finally:
            if active_counter is not None:
                active_counter[sess] -= 1

    monkeypatch.setattr(registry_mod, "execute_command", _spy_execute)


class TestFlockSingleDaemon:
    def test_concurrent_spawns_converge_to_single_winner_with_stale_files(
        self, tmp_path: Path
    ) -> None:
        sock_path = tmp_path / "camoufox-cli.sock"
        pid_path = tmp_path / "camoufox-cli.pid"
        lock_path = tmp_path / "camoufox-cli.lock"

        # Pre-populate stale pid and leftover closed Unix socket file.
        _ = pid_path.write_text("999999")
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(sock_path))
        stale.close()

        procs: list[subprocess.Popen[bytes]] = []
        for _ in range(6):
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "camoufox_cli",
                        "--runtime-dir",
                        str(tmp_path),
                        "--timeout",
                        "30",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            )

        try:
            # Wait for the single winner socket to accept connections.
            deadline = time.monotonic() + 10.0
            resp: Response | None = None
            while time.monotonic() < deadline:
                try:
                    resp = asyncio.run(
                        _send_async_command(
                            str(sock_path),
                            {"id": "s1", "action": "sessions", "params": {}},
                        )
                    )
                    break
                except OSError:
                    time.sleep(0.05)

            assert isinstance(resp, OkResponse)
            assert resp.data is not None
            assert resp.data.sessions == []

            # Give losing spawns a moment to finish exiting.
            exit_deadline = time.monotonic() + 5.0
            while time.monotonic() < exit_deadline:
                alive = [p for p in procs if p.poll() is None]
                if len(alive) == 1:
                    break
                time.sleep(0.05)

            alive = [p for p in procs if p.poll() is None]
            losers = [p for p in procs if p.poll() is not None]
            assert len(alive) == 1
            assert len(losers) == 5
            assert all(p.returncode == 0 for p in losers)

            winner = alive[0]
            assert int(pid_path.read_text().strip()) == winner.pid
            assert lock_path.exists()

            # Shut down winner via SIGTERM and verify socket & pid are unlinked
            # while lock file remains.
            winner.send_signal(signal.SIGTERM)
            rc = winner.wait(timeout=10)
            assert rc == 0
            assert not sock_path.exists()
            assert not pid_path.exists()
            assert lock_path.exists()
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    _ = p.wait(timeout=5)

    async def test_losing_server_does_not_touch_winner_files(
        self, tmp_path: Path
    ) -> None:
        winner = _tmp_server(tmp_path)
        task = asyncio.create_task(winner.serve(install_signals=False))
        await _wait_for_socket(winner.socket_path)

        try:
            sock_inode = os.stat(winner.socket_path).st_ino
            pid_inode = os.stat(winner.pid_path).st_ino

            loser = _tmp_server(tmp_path)
            won = await loser.serve(install_signals=False)
            assert won is False
            assert os.stat(winner.socket_path).st_ino == sock_inode
            assert os.stat(winner.pid_path).st_ino == pid_inode
            assert os.path.exists(winner.lock_path)
        finally:
            winner._request_shutdown("test cleanup")
            _ = await task


class TestAsyncUnixServer:
    async def test_uses_somaxconn_backlog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded_backlogs: list[int] = []
        orig_start_unix_server = asyncio.start_unix_server

        async def _spy_start_unix_server(
            client_connected_cb: Callable[
                [asyncio.StreamReader, asyncio.StreamWriter],
                Coroutine[object, object, None],
            ],
            path: str | None = None,
            *,
            backlog: int = 100,
            limit: int = 65536,
        ) -> asyncio.Server:
            recorded_backlogs.append(backlog)
            return await orig_start_unix_server(
                client_connected_cb, path=path, backlog=backlog, limit=limit
            )

        monkeypatch.setattr(asyncio, "start_unix_server", _spy_start_unix_server)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        resp = await _send_async_command(
            server.socket_path, {"id": "c1", "action": "sessions", "params": {}}
        )
        assert resp.success is True
        server._request_shutdown("test done")
        _ = await task

        assert recorded_backlogs == [socket.SOMAXCONN]

    async def test_serves_many_concurrent_clients(self, tmp_path: Path) -> None:
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            responses = await asyncio.gather(
                *[
                    _send_async_command(
                        server.socket_path,
                        {"id": f"r{i}", "action": "url", "params": {}},
                    )
                    for i in range(20)
                ]
            )
            assert [r.id for r in responses] == [f"r{i}" for i in range(20)]
            assert all(isinstance(r, ErrorResponse) for r in responses)
        finally:
            server._request_shutdown("test done")
            _ = await task

        assert not os.path.exists(server.socket_path)
        assert not os.path.exists(server.pid_path)
        assert os.path.exists(server.lock_path)

    async def test_idle_timeout_shuts_down_server_when_no_browser_launched(
        self, tmp_path: Path
    ) -> None:
        server = _tmp_server(tmp_path, timeout_s=0)
        task = asyncio.create_task(server.serve(install_signals=False))

        _ = await asyncio.wait_for(task, timeout=2.0)

        assert not os.path.exists(server.socket_path)
        assert not os.path.exists(server.pid_path)
        assert os.path.exists(server.lock_path)

    async def test_concurrent_open_same_session_serializes_launch_and_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_counts: dict[str, int] = {}
        active_counter: dict[str, int] = {}
        max_concurrent: dict[str, int] = {}
        _install_fake_browser_ops(
            monkeypatch,
            blocked_launch_browsers={"default"},
            active_counter=active_counter,
            max_concurrent_by_session=max_concurrent,
            launch_counts=launch_counts,
        )

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            responses = await asyncio.gather(
                *[
                    _send_async_command(
                        server.socket_path,
                        {
                            "id": f"o{i}",
                            "action": "open",
                            "session": "default",
                            "params": {"url": f"https://example.com/{i}"},
                        },
                    )
                    for i in range(5)
                ]
            )
            assert all(isinstance(r, OkResponse) for r in responses)
            assert launch_counts == {"default": 1}
            assert max_concurrent == {"default": 1}
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "close", "action": "close", "session": "default", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_multiple_sessions_run_concurrently_with_independent_configs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_configs: dict[str, BrowserLaunchConfig] = {}
        _install_fake_browser_ops(
            monkeypatch,
            launch_configs=launch_configs,
            slow_action_delay=0.25,
            slow_session="slow",
        )

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            r_slow_open = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "slow",
                    "params": {
                        "url": "https://example.com/1",
                        "headless": False,
                        "proxy": "http://127.0.0.1:8080",
                        "geoip": False,
                        "locale": "en-US",
                    },
                },
            )
            r_fast_open = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "fast",
                    "params": {
                        "url": "https://example.com/2",
                        "headless": True,
                        "persistent": str(tmp_path / "prof-fast"),
                        "locale": "fr-FR",
                    },
                },
            )
            assert isinstance(r_slow_open, OkResponse)
            assert isinstance(r_fast_open, OkResponse)
            assert launch_configs["slow"] == BrowserLaunchConfig(
                headless=False,
                proxy="http://127.0.0.1:8080",
                geoip=False,
                locale="en-US",
            )
            assert launch_configs["fast"] == BrowserLaunchConfig(
                headless=True,
                persistent=str(tmp_path / "prof-fast"),
                locale="fr-FR",
            )

            # Query sessions list -> sorted active sessions.
            sess_resp = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(sess_resp, OkResponse)
            assert sess_resp.data is not None
            assert sess_resp.data.sessions == [
                SessionInfo(name="fast", browser="fast", shared=False),
                SessionInfo(name="slow", browser="slow", shared=False),
            ]

            # Run a slow command on 'slow' and a fast command on 'fast' concurrently;
            # 'fast' must complete well before 'slow' finishes.
            completion_order: list[str] = []

            async def _run_and_record(sess: str) -> Response:
                r = await _send_async_command(
                    server.socket_path,
                    {"id": sess, "action": "url", "session": sess, "params": {}},
                )
                completion_order.append(sess)
                return r

            t_slow = asyncio.create_task(_run_and_record("slow"))
            await asyncio.sleep(0.02)
            t_fast = asyncio.create_task(_run_and_record("fast"))

            res_fast, res_slow = await asyncio.gather(t_fast, t_slow)
            assert isinstance(res_fast, OkResponse)
            assert isinstance(res_slow, OkResponse)
            assert completion_order == ["fast", "slow"]
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c1", "action": "close", "session": "slow", "params": {}},
            )
            # Daemon remains alive while 'fast' is still open.
            assert not task.done()
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c2", "action": "close", "session": "fast", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_per_session_idle_timeout_closes_only_idle_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(monkeypatch)

        server = _tmp_server(tmp_path, timeout_s=60.0)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "ephemeral",
                    "params": {"url": "https://a", "timeout": 0.05},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "keeper",
                    "params": {"url": "https://b", "timeout": 60.0},
                },
            )

            await asyncio.sleep(0.15)
            assert not task.done()

            sess_resp = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(sess_resp, OkResponse)
            assert sess_resp.data is not None
            assert sess_resp.data.sessions == [
                SessionInfo(name="keeper", browser="keeper", shared=False)
            ]

            # Commands on keeper still succeed.
            url_resp = await _send_async_command(
                server.socket_path,
                {"id": "u1", "action": "url", "session": "keeper", "params": {}},
            )
            assert isinstance(url_resp, OkResponse)
        finally:
            if not task.done():
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": "c", "action": "close", "session": "keeper", "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_failed_launch_rolls_back_and_retry_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(monkeypatch, fail_once_browsers={"flaky"})

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            fail_resp = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "flaky",
                    "params": {"url": "https://example.com"},
                },
            )
            assert isinstance(fail_resp, ErrorResponse)
            assert "Simulated launch failure" in fail_resp.error
            assert not task.done()

            sess_resp = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(sess_resp, OkResponse)
            assert sess_resp.data is not None
            assert sess_resp.data.sessions == []

            retry_resp = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "flaky",
                    "params": {"url": "https://example.com"},
                },
            )
            assert isinstance(retry_resp, OkResponse)
        finally:
            with contextlib.suppress(Exception):
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": "c", "action": "close", "session": "flaky", "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_immediate_shutdown_when_last_browser_closes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(monkeypatch)
        server = _tmp_server(tmp_path, timeout_s=300.0)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        _ = await _send_async_command(
            server.socket_path,
            {
                "id": "o1",
                "action": "open",
                "session": "only",
                "params": {"url": "https://example.com"},
            },
        )
        close_resp = await _send_async_command(
            server.socket_path,
            {"id": "c1", "action": "close", "session": "only", "params": {}},
        )
        assert isinstance(close_resp, OkResponse)

        # Must exit immediately without waiting for the 300s idle timeout.
        _ = await asyncio.wait_for(task, timeout=2.0)
        assert not os.path.exists(server.socket_path)
        assert not os.path.exists(server.pid_path)
        assert os.path.exists(server.lock_path)

    async def test_inflight_command_not_reaped_past_timeout_then_reaped_when_idle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(
            monkeypatch, slow_action_delay=0.2, slow_session="busy"
        )

        server = _tmp_server(tmp_path, timeout_s=60.0)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        _ = await _send_async_command(
            server.socket_path,
            {
                "id": "o1",
                "action": "open",
                "session": "busy",
                "params": {"url": "https://example.com", "timeout": 0.06},
            },
        )
        # Keep 'keeper' alive so daemon stays up after 'busy' eventually times out.
        _ = await _send_async_command(
            server.socket_path,
            {
                "id": "o2",
                "action": "open",
                "session": "keeper",
                "params": {"url": "https://example.com", "timeout": 60.0},
            },
        )

        try:
            # Slow command runs 0.2s > 0.06s timeout; must NOT be reaped mid-flight.
            slow_resp = await _send_async_command(
                server.socket_path,
                {"id": "u1", "action": "url", "session": "busy", "params": {}},
            )
            assert isinstance(slow_resp, OkResponse)

            # Once idle past 0.06s, watchdog reaps 'busy' while keeping 'keeper'.
            await asyncio.sleep(0.15)
            sess_resp = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(sess_resp, OkResponse)
            assert sess_resp.data is not None
            assert sess_resp.data.sessions == [
                SessionInfo(name="keeper", browser="keeper", shared=False)
            ]
        finally:
            if not task.done():
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": "c", "action": "close", "session": "keeper", "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)


class TestSharedBrowsersAndTenantSessions:
    async def test_shared_browser_auto_starts_no_phantom_tab_and_joins_peers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_counts: dict[str, int] = {}
        contexts: dict[str, _FakeContext] = {}
        _install_fake_browser_ops(
            monkeypatch,
            launch_counts=launch_counts,
            contexts_by_browser=contexts,
        )

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            r1 = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://one.test"},
                },
            )
            assert isinstance(r1, OkResponse)
            assert launch_counts == {"pool": 1}
            assert len(contexts["pool"].pages) == 1

            r2 = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://two.test"},
                },
            )
            assert isinstance(r2, OkResponse)
            assert launch_counts == {"pool": 1}
            assert len(contexts["pool"].pages) == 2

            # Each Tenant Session sees only its own Tab.
            t1 = await _send_async_command(
                server.socket_path,
                {"id": "t1", "action": "tabs", "session": "w1", "params": {}},
            )
            t2 = await _send_async_command(
                server.socket_path,
                {"id": "t2", "action": "tabs", "session": "w2", "params": {}},
            )
            assert isinstance(t1, OkResponse) and t1.data is not None
            assert isinstance(t2, OkResponse) and t2.data is not None
            assert t1.data.tabs is not None and [t["url"] for t in t1.data.tabs] == [
                "https://one.test"
            ]
            assert t2.data.tabs is not None and [t["url"] for t in t2.data.tabs] == [
                "https://two.test"
            ]

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert ls.data.sessions == [
                SessionInfo(name="w1", browser="pool", shared=True),
                SessionInfo(name="w2", browser="pool", shared=True),
            ]
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c1", "action": "close", "session": "w1", "params": {}},
            )
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c2", "action": "close", "session": "w2", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_flat_namespace_collisions_and_share_conflicts_fail_loudly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(monkeypatch)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            # 1. --share x --session x fails immediately.
            same = await _send_async_command(
                server.socket_path,
                {
                    "id": "c1",
                    "action": "open",
                    "session": "x",
                    "share": "x",
                    "params": {"url": "https://x.test"},
                },
            )
            assert isinstance(same, ErrorResponse)
            assert "same name" in same.error

            # Start Standalone 'solo' and Shared Browser 'pool' with Tenant 'w1'.
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "os",
                    "action": "open",
                    "session": "solo",
                    "params": {"url": "https://solo.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test"},
                },
            )

            # 2. Cannot --share an active Standalone Session.
            err_join_solo = await _send_async_command(
                server.socket_path,
                {
                    "id": "c2",
                    "action": "open",
                    "session": "w2",
                    "share": "solo",
                    "params": {"url": "https://x.test"},
                },
            )
            assert isinstance(err_join_solo, ErrorResponse)
            assert "Standalone Session" in err_join_solo.error

            # 3. Cannot attach an active Standalone Session to a Shared Browser.
            err_solo_share = await _send_async_command(
                server.socket_path,
                {
                    "id": "c3",
                    "action": "open",
                    "session": "solo",
                    "share": "pool",
                    "params": {"url": "https://x.test"},
                },
            )
            assert isinstance(err_solo_share, ErrorResponse)
            assert "Standalone Session" in err_solo_share.error

            # 4. Cannot use active Shared Browser name as --session.
            err_sess_pool = await _send_async_command(
                server.socket_path,
                {
                    "id": "c4",
                    "action": "open",
                    "session": "pool",
                    "params": {"url": "https://x.test"},
                },
            )
            assert isinstance(err_sess_pool, ErrorResponse)
            assert "Shared Browser" in err_sess_pool.error

            # 5. Cannot use active Tenant Session name as --share.
            err_share_w1 = await _send_async_command(
                server.socket_path,
                {
                    "id": "c5",
                    "action": "open",
                    "session": "w2",
                    "share": "w1",
                    "params": {"url": "https://x.test"},
                },
            )
            assert isinstance(err_share_w1, ErrorResponse)
            assert "Tenant Session" in err_share_w1.error

            # 6. Cannot rebind active Tenant Session to a different Shared Browser.
            err_rebind = await _send_async_command(
                server.socket_path,
                {
                    "id": "c6",
                    "action": "url",
                    "session": "w1",
                    "share": "other",
                    "params": {},
                },
            )
            assert isinstance(err_rebind, ErrorResponse)
            assert "already attached to Shared Browser 'pool'" in err_rebind.error

            # Repeating --share is a no-op; omitting routes via daemon memory.
            ok_repeat = await _send_async_command(
                server.socket_path,
                {
                    "id": "r_rep",
                    "action": "url",
                    "session": "w1",
                    "share": "pool",
                    "params": {},
                },
            )
            ok_omitted = await _send_async_command(
                server.socket_path,
                {"id": "r_omit", "action": "url", "session": "w1", "params": {}},
            )
            assert isinstance(ok_repeat, OkResponse)
            assert isinstance(ok_omitted, OkResponse)
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cs", "action": "close", "session": "solo", "params": {}},
            )
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cw", "action": "close", "session": "w1", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_pageless_commands_and_failed_shared_open_do_not_leak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_counts: dict[str, int] = {}
        _install_fake_browser_ops(
            monkeypatch,
            fail_once_browsers={"pool"},
            launch_counts=launch_counts,
        )

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            # Non-open on inactive Tenant Session fails loudly without leaking state.
            for action in ("url", "tabs", "cookies"):
                r = await _send_async_command(
                    server.socket_path,
                    {
                        "id": f"bad_{action}",
                        "action": action,
                        "session": "ghost",
                        "share": "pool",
                        "params": {},
                    },
                )
                assert isinstance(r, ErrorResponse)
            assert launch_counts == {}
            assert server.registry._sessions == {}
            assert server.registry._shared_browsers == {}

            # Open with empty URL fails before launching or leaving empty state.
            empty_url = await _send_async_command(
                server.socket_path,
                {
                    "id": "empty",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": ""},
                },
            )
            assert isinstance(empty_url, ErrorResponse)
            assert server.registry._sessions == {}
            assert server.registry._shared_browsers == {}

            # Failed launch rolls back w1 and pool cleanly so retry succeeds.
            fail_open = await _send_async_command(
                server.socket_path,
                {
                    "id": "f1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://retry.test"},
                },
            )
            assert isinstance(fail_open, ErrorResponse)
            assert server.registry._sessions == {}
            assert server.registry._shared_browsers == {}

            ok_open = await _send_async_command(
                server.socket_path,
                {
                    "id": "f2",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://retry.test"},
                },
            )
            assert isinstance(ok_open, OkResponse)
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c", "action": "close", "session": "w1", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_teardown_close_close_tab_last_and_idle_timeout_on_shared_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        browser_closes: dict[str, int] = {}
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(
            monkeypatch,
            browser_closes=browser_closes,
            pages_by_session=pages_by_session,
        )

        server = _tmp_server(tmp_path, timeout_s=60.0)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test", "timeout": 60.0},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://w2.test", "timeout": 60.0},
                },
            )

            # 1. Closing w1 removes only w1's tab; Shared Browser stays open.
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cw1", "action": "close", "session": "w1", "params": {}},
            )
            assert pages_by_session["w1"][0].closed is True
            assert pages_by_session["w2"][0].closed is False
            assert browser_closes == {}
            assert not task.done()

            # 2. w1 name is reusable; close-tab on w1's last tab removes w1 cleanly.
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1b",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1b.test", "timeout": 60.0},
                },
            )
            ct = await _send_async_command(
                server.socket_path,
                {"id": "ct1", "action": "close-tab", "session": "w1", "params": {}},
            )
            assert isinstance(ct, OkResponse)
            assert pages_by_session["w1"][1].closed is True
            assert pages_by_session["w2"][0].closed is False
            assert browser_closes == {}

            # 3. Idle timeout on 'short' reaps only 'short' while 'w2' stays active.
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "oshort",
                    "action": "open",
                    "session": "short",
                    "share": "pool",
                    "params": {"url": "https://short.test", "timeout": 0.05},
                },
            )
            await asyncio.sleep(0.15)
            assert pages_by_session["short"][0].closed is True
            assert pages_by_session["w2"][0].closed is False
            assert browser_closes == {}

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert ls.data.sessions == [
                SessionInfo(name="w2", browser="pool", shared=True)
            ]

            # 4. Closing the last Tenant Session closes the Shared Browser & daemon.
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cw2", "action": "close", "session": "w2", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)
            assert browser_closes == {"pool": 1}
        finally:
            if not task.done():
                server._request_shutdown("test cleanup")
                _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_concurrent_tenant_sessions_on_shared_browser_do_not_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_browser_ops(
            monkeypatch, slow_action_delay=0.25, slow_session="w_slow"
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "w_slow",
                    "share": "pool",
                    "params": {"url": "https://slow.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "w_fast",
                    "share": "pool",
                    "params": {"url": "https://fast.test"},
                },
            )

            completion_order: list[str] = []

            async def _run(sess: str) -> Response:
                resp = await _send_async_command(
                    server.socket_path,
                    {"id": sess, "action": "url", "session": sess, "params": {}},
                )
                completion_order.append(sess)
                return resp

            t_slow = asyncio.create_task(_run("w_slow"))
            await asyncio.sleep(0.02)
            t_fast = asyncio.create_task(_run("w_fast"))

            res_fast, res_slow = await asyncio.gather(t_fast, t_slow)
            assert isinstance(res_fast, OkResponse)
            assert isinstance(res_slow, OkResponse)
            assert completion_order == ["w_fast", "w_slow"]
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c1", "action": "close", "session": "w_slow", "params": {}},
            )
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c2", "action": "close", "session": "w_fast", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_reattach_during_last_tenant_close_does_not_race(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_counts: dict[str, int] = {}
        browser_closes: dict[str, int] = {}
        _install_fake_browser_ops(
            monkeypatch,
            launch_counts=launch_counts,
            browser_closes=browser_closes,
        )

        orig_close = BrowserRuntime.close
        closing_started = asyncio.Event()
        allow_close_finish = asyncio.Event()

        async def _slow_close(self: BrowserRuntime) -> None:
            async with self._launch_lock:
                closing_started.set()
                _ = await allow_close_finish.wait()
                was_running = self._camoufox is not None
                self._camoufox = None
                self._context = None
                self._launch_config = None
                if was_running:
                    browser_closes[self.browser_id] = (
                        browser_closes.get(self.browser_id, 0) + 1
                    )

        del orig_close

        monkeypatch.setattr(BrowserRuntime, "close", _slow_close)

        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test"},
                },
            )

            close_task = asyncio.create_task(
                _send_async_command(
                    server.socket_path,
                    {"id": "c1", "action": "close", "session": "w1", "params": {}},
                )
            )
            _ = await closing_started.wait()

            # w2 opens on the same Shared Browser while w1 is still closing it;
            # Shared Browser entry must remain reserved until close() completes.
            open_w2_task = asyncio.create_task(
                _send_async_command(
                    server.socket_path,
                    {
                        "id": "o2",
                        "action": "open",
                        "session": "w2",
                        "share": "pool",
                        "params": {"url": "https://w2.test"},
                    },
                )
            )
            await asyncio.sleep(0.03)
            assert not open_w2_task.done()

            allow_close_finish.set()
            r_close, r_open_w2 = await asyncio.gather(close_task, open_w2_task)
            assert isinstance(r_close, OkResponse)
            assert isinstance(r_open_w2, OkResponse)
            assert not task.done()
            assert launch_counts == {"pool": 2}
            assert browser_closes == {"pool": 1}

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert ls.data.sessions == [
                SessionInfo(name="w2", browser="pool", shared=True)
            ]
        finally:
            allow_close_finish.set()
            if not task.done():
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": "cw2", "action": "close", "session": "w2", "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)


class TestDaemonRuntimeGuard:
    def test_contention_raises_without_touching_winner_files_and_keeps_lock(
        self, tmp_path: Path
    ) -> None:
        paths = resolve_runtime_paths(str(tmp_path))
        with DaemonRuntimeGuard(paths):
            assert os.path.exists(paths.lock_path)
            assert os.path.exists(paths.pid_path)
            pid_inode = os.stat(paths.pid_path).st_ino

            with (
                pytest.raises(DaemonAlreadyRunningError) as exc_info,
                DaemonRuntimeGuard(paths),
            ):
                pass

            assert exc_info.value.lock_path == paths.lock_path
            assert exc_info.value.existing_pid == str(os.getpid())
            assert os.stat(paths.pid_path).st_ino == pid_inode

        assert not os.path.exists(paths.pid_path)
        assert os.path.exists(paths.lock_path)


class TestIdleTimer:
    async def test_generation_cancellation_prevents_already_queued_callback(
        self,
    ) -> None:
        fired: list[int] = []
        timer = IdleTimer(0.0, fired.append)

        gen1 = timer.arm()
        # Cancel immediately after scheduling on the loop: even once call_later(0)
        # runs on the next tick, the generation mismatch must suppress it.
        timer.cancel()
        assert gen1 != timer.generation
        await asyncio.sleep(0.01)
        assert fired == []

        gen2 = timer.arm()
        await asyncio.sleep(0.01)
        assert fired == [gen2]


class TestDynamicTabLifecycle:
    async def test_popup_attribution_and_scoped_tab_injection_on_shared_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(monkeypatch, pages_by_session=pages_by_session)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://w2.test"},
                },
            )

            # Confirm baselines are settled (no unsolicited tab injection).
            u1_base = await _send_async_command(
                server.socket_path,
                {"id": "u1b", "action": "url", "session": "w1", "params": {}},
            )
            u2_base = await _send_async_command(
                server.socket_path,
                {"id": "u2b", "action": "url", "session": "w2", "params": {}},
            )
            assert isinstance(u1_base, OkResponse)
            assert u1_base.data is not None and u1_base.data.tabs is None
            assert isinstance(u2_base, OkResponse)
            assert u2_base.data is not None and u2_base.data.tabs is None

            # Spawn popup and nested popup on w1.
            pop1 = pages_by_session["w1"][0].emit_popup("https://pop1.test")
            _ = pop1.emit_popup("https://pop2.test")

            # w2 receives NO tab-change injection and cannot see or switch to popups.
            u2_after = await _send_async_command(
                server.socket_path,
                {"id": "u2a", "action": "url", "session": "w2", "params": {}},
            )
            assert isinstance(u2_after, OkResponse)
            assert u2_after.data is not None and u2_after.data.tabs is None

            t2 = await _send_async_command(
                server.socket_path,
                {"id": "t2", "action": "tabs", "session": "w2", "params": {}},
            )
            assert isinstance(t2, OkResponse) and t2.data is not None
            assert t2.data.tabs is not None and [t["url"] for t in t2.data.tabs] == [
                "https://w2.test"
            ]

            sw2_err = await _send_async_command(
                server.socket_path,
                {
                    "id": "sw2",
                    "action": "switch",
                    "session": "w2",
                    "params": {"index": 1},
                },
            )
            assert isinstance(sw2_err, ErrorResponse)

            # w1 receives scoped tab-change injection with all 3 owned Tabs.
            u1_after = await _send_async_command(
                server.socket_path,
                {"id": "u1a", "action": "url", "session": "w1", "params": {}},
            )
            assert isinstance(u1_after, OkResponse) and u1_after.data is not None
            assert u1_after.data.tabs is not None
            assert [t["url"] for t in u1_after.data.tabs] == [
                "https://w1.test",
                "https://pop1.test",
                "https://pop2.test",
            ]

            sw1_ok = await _send_async_command(
                server.socket_path,
                {
                    "id": "sw1",
                    "action": "switch",
                    "session": "w1",
                    "params": {"index": 2},
                },
            )
            assert isinstance(sw1_ok, OkResponse)

            # Subsequent w1 command sees no further diff.
            u1_steady = await _send_async_command(
                server.socket_path,
                {"id": "u1s", "action": "url", "session": "w1", "params": {}},
            )
            assert isinstance(u1_steady, OkResponse) and u1_steady.data is not None
            assert u1_steady.data.url == "https://pop2.test"
            assert u1_steady.data.tabs is None
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c1", "action": "close", "session": "w1", "params": {}},
            )
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c2", "action": "close", "session": "w2", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_external_non_last_tab_close_promotes_and_injects_only_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(monkeypatch, pages_by_session=pages_by_session)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://w2.test"},
                },
            )

            pop1 = pages_by_session["w1"][0].emit_popup("https://pop1.test")
            pop2 = pop1.emit_popup("https://pop2.test")
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "sw1",
                    "action": "switch",
                    "session": "w1",
                    "params": {"index": 2},
                },
            )

            # External close of active pop2 promotes pop1 and injects w1 tabs only.
            pop2.close_externally()

            u2_resp = await _send_async_command(
                server.socket_path,
                {"id": "u2", "action": "url", "session": "w2", "params": {}},
            )
            assert isinstance(u2_resp, OkResponse) and u2_resp.data is not None
            assert u2_resp.data.tabs is None

            u1_resp = await _send_async_command(
                server.socket_path,
                {"id": "u1", "action": "url", "session": "w1", "params": {}},
            )
            assert isinstance(u1_resp, OkResponse) and u1_resp.data is not None
            assert u1_resp.data.url == "https://pop1.test"
            assert u1_resp.data.tabs is not None
            assert [(t["url"], t["active"]) for t in u1_resp.data.tabs] == [
                ("https://w1.test", False),
                ("https://pop1.test", True),
            ]

            # External close of non-active w1 tab keeps pop1 active and injects w1 only.
            pages_by_session["w1"][0].close_externally()

            u2_resp2 = await _send_async_command(
                server.socket_path,
                {"id": "u2b", "action": "url", "session": "w2", "params": {}},
            )
            assert isinstance(u2_resp2, OkResponse) and u2_resp2.data is not None
            assert u2_resp2.data.tabs is None

            u1_resp2 = await _send_async_command(
                server.socket_path,
                {"id": "u1b", "action": "url", "session": "w1", "params": {}},
            )
            assert isinstance(u1_resp2, OkResponse) and u1_resp2.data is not None
            assert u1_resp2.data.url == "https://pop1.test"
            assert u1_resp2.data.tabs is not None
            assert [(t["url"], t["active"]) for t in u1_resp2.data.tabs] == [
                ("https://pop1.test", True)
            ]
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c1", "action": "close", "session": "w1", "params": {}},
            )
            _ = await _send_async_command(
                server.socket_path,
                {"id": "c2", "action": "close", "session": "w2", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_external_last_tab_close_on_shared_browser_drains_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        browser_closes: dict[str, int] = {}
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(
            monkeypatch,
            browser_closes=browser_closes,
            pages_by_session=pages_by_session,
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://w1.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://w2.test"},
                },
            )

            # Closing w1's only Tab unregisters w1; pool & w2 stay alive.
            pages_by_session["w1"][0].close_externally()
            await asyncio.sleep(0.02)

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert ls.data.sessions == [
                SessionInfo(name="w2", browser="pool", shared=True)
            ]
            assert browser_closes == {}
            assert not task.done()

            u2 = await _send_async_command(
                server.socket_path,
                {"id": "u2", "action": "url", "session": "w2", "params": {}},
            )
            assert isinstance(u2, OkResponse) and u2.data is not None
            assert u2.data.tabs is None

            # Closing w2's only Tab closes pool and shuts down the daemon.
            pages_by_session["w2"][0].close_externally()
            _ = await asyncio.wait_for(task, timeout=2.0)
            assert browser_closes == {"pool": 1}
        finally:
            if not task.done():
                server._request_shutdown("test cleanup")
                _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_external_last_tab_close_standalone_and_log_context(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        browser_closes: dict[str, int] = {}
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(
            monkeypatch,
            browser_closes=browser_closes,
            pages_by_session=pages_by_session,
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            with caplog.at_level(logging.INFO, logger="camoufox_cli"):
                _ = await _send_async_command(
                    server.socket_path,
                    {
                        "id": "os1",
                        "action": "open",
                        "session": "s1",
                        "params": {"url": "https://s1.test"},
                    },
                )
                _ = await _send_async_command(
                    server.socket_path,
                    {
                        "id": "os2",
                        "action": "open",
                        "session": "s2",
                        "params": {"url": "https://s2.test"},
                    },
                )

                pop1 = pages_by_session["s1"][0].emit_popup("https://s1pop.test")
                pop1.close_externally()

                pages_by_session["s1"][0].close_externally()
                await asyncio.sleep(0.02)

                assert browser_closes == {"s1": 1}
                assert not task.done()

                pages_by_session["s2"][0].close_externally()
                _ = await asyncio.wait_for(task, timeout=2.0)
                assert browser_closes == {"s1": 1, "s2": 1}

            assert "Attributed popup Tab (https://s1pop.test)" in caplog.text
            assert "session=s1 browser=s1" in caplog.text
            assert "closed externally" in caplog.text
            assert "session=s2 browser=s2" in caplog.text
        finally:
            if not task.done():
                server._request_shutdown("test cleanup")
                _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_external_last_tab_close_mid_command_tears_down_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        browser_closes: dict[str, int] = {}
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(
            monkeypatch,
            slow_action_delay=0.1,
            slow_session="solo",
            browser_closes=browser_closes,
            pages_by_session=pages_by_session,
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "solo",
                    "params": {"url": "https://solo.test"},
                },
            )

            cmd_task = asyncio.create_task(
                _send_async_command(
                    server.socket_path,
                    {"id": "u1", "action": "url", "session": "solo", "params": {}},
                )
            )
            await asyncio.sleep(0.02)
            pages_by_session["solo"][0].close_externally()

            resp = await asyncio.wait_for(cmd_task, timeout=2.0)
            assert isinstance(resp, ErrorResponse)
            _ = await asyncio.wait_for(task, timeout=2.0)
            assert browser_closes == {"solo": 1}
        finally:
            if not task.done():
                server._request_shutdown("test cleanup")
                _ = await asyncio.wait_for(task, timeout=2.0)


class TestLaunchFlagConflicts:
    async def test_standalone_renavigation_omitted_matching_and_conflicts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(monkeypatch, pages_by_session=pages_by_session)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        initial_params: dict[str, object] = {
            "url": "https://one.test",
            "headless": False,
            "persistent": str(tmp_path / "prof-solo"),
            "proxy": "http://127.0.0.1:8080",
            "geoip": False,
            "locale": "en-US",
        }
        try:
            r0 = await _send_async_command(
                server.socket_path,
                {
                    "id": "o0",
                    "action": "open",
                    "session": "solo",
                    "params": initial_params,
                },
            )
            assert isinstance(r0, OkResponse)

            # Omitting launch flags on re-navigation succeeds.
            r_omit = await _send_async_command(
                server.socket_path,
                {
                    "id": "o_omit",
                    "action": "open",
                    "session": "solo",
                    "params": {"url": "https://two.test"},
                },
            )
            assert isinstance(r_omit, OkResponse)
            assert pages_by_session["solo"][0].url == "https://two.test"

            # Repeating matching explicit launch flags succeeds.
            r_match = await _send_async_command(
                server.socket_path,
                {
                    "id": "o_match",
                    "action": "open",
                    "session": "solo",
                    "params": {**initial_params, "url": "https://three.test"},
                },
            )
            assert isinstance(r_match, OkResponse)
            assert pages_by_session["solo"][0].url == "https://three.test"

            # Every conflicting explicit flag fails loudly without navigating.
            solo_seed = tmp_path / "seed"
            solo_seed.mkdir()
            conflict_cases: list[tuple[dict[str, object], str]] = [
                ({"headless": True}, FLAG_HEADED),
                ({"persistent": str(tmp_path / "other")}, FLAG_PERSISTENT),
                ({"proxy": "http://127.0.0.1:9090"}, FLAG_PROXY),
                ({"geoip": True}, FLAG_NO_GEOIP),
                ({"locale": "fr-FR"}, FLAG_LOCALE),
                ({"clone_from": str(solo_seed)}, FLAG_CLONE_FROM),
            ]
            with caplog.at_level(logging.WARNING, logger="camoufox_cli.browser"):
                for i, (override, expected_flag) in enumerate(conflict_cases):
                    resp = await _send_async_command(
                        server.socket_path,
                        {
                            "id": f"bad_{i}",
                            "action": "open",
                            "session": "solo",
                            "params": {"url": "https://blocked.test", **override},
                        },
                    )
                    assert isinstance(resp, ErrorResponse)
                    assert expected_flag in resp.error
                    assert pages_by_session["solo"][0].url == "https://three.test"

            assert "Rejected conflicting launch flags" in caplog.text
            assert "session=solo browser=solo shared=False" in caplog.text
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cs", "action": "close", "session": "solo", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_shared_browser_tenant_join_and_renavigation_conflicts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        contexts: dict[str, _FakeContext] = {}
        pages_by_session: dict[str, list[_FakePage]] = {}
        _install_fake_browser_ops(
            monkeypatch,
            contexts_by_browser=contexts,
            pages_by_session=pages_by_session,
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        initial_params: dict[str, object] = {
            "url": "https://w1.test",
            "headless": False,
            "persistent": str(tmp_path / "prof-pool"),
            "proxy": "http://127.0.0.1:8080",
            "geoip": False,
            "locale": "en-US",
        }
        try:
            r1 = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": initial_params,
                },
            )
            assert isinstance(r1, OkResponse)

            # Peer joining with omitted flags succeeds.
            r2 = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {"url": "https://w2.test"},
                },
            )
            assert isinstance(r2, OkResponse)

            # Peer joining with matching explicit flags succeeds.
            r3 = await _send_async_command(
                server.socket_path,
                {
                    "id": "ow3",
                    "action": "open",
                    "session": "w3",
                    "share": "pool",
                    "params": {**initial_params, "url": "https://w3.test"},
                },
            )
            assert isinstance(r3, OkResponse)
            assert len(contexts["pool"].pages) == 3

            # Conflicting join leaves no Tab and no leaked Session in registry.
            with caplog.at_level(logging.WARNING, logger="camoufox_cli.browser"):
                bad_join = await _send_async_command(
                    server.socket_path,
                    {
                        "id": "bad_join",
                        "action": "open",
                        "session": "w_bad",
                        "share": "pool",
                        "params": {
                            "url": "https://bad.test",
                            "headless": True,
                            "locale": "de-DE",
                        },
                    },
                )
            assert isinstance(bad_join, ErrorResponse)
            assert "Shared Browser 'pool'" in bad_join.error
            assert FLAG_HEADED in bad_join.error
            assert FLAG_LOCALE in bad_join.error
            assert len(contexts["pool"].pages) == 3
            assert "session=w_bad browser=pool shared=True" in caplog.text

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert [s.name for s in ls.data.sessions or []] == ["w1", "w2", "w3"]

            # Active Tenant re-navigating with conflicting flags fails.
            bad_renav = await _send_async_command(
                server.socket_path,
                {
                    "id": "bad_renav",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {
                        "url": "https://blocked.test",
                        "proxy": "http://127.0.0.1:9999",
                    },
                },
            )
            assert isinstance(bad_renav, ErrorResponse)
            assert FLAG_PROXY in bad_renav.error
            assert pages_by_session["w1"][0].url == "https://w1.test"

            # Shared Browser launched with --clone-from checks matching & conflicting.
            seed_path = tmp_path / "seed"
            seed_path.mkdir()
            seed_dir = str(seed_path)
            r_clone = await _send_async_command(
                server.socket_path,
                {
                    "id": "oc1",
                    "action": "open",
                    "session": "cw1",
                    "share": "cloned_pool",
                    "params": {"url": "https://c1.test", "clone_from": seed_dir},
                },
            )
            assert isinstance(r_clone, OkResponse)

            r_clone_match = await _send_async_command(
                server.socket_path,
                {
                    "id": "oc2",
                    "action": "open",
                    "session": "cw2",
                    "share": "cloned_pool",
                    "params": {"url": "https://c2.test", "clone_from": seed_dir},
                },
            )
            assert isinstance(r_clone_match, OkResponse)

            other_seed = tmp_path / "other-seed"
            other_seed.mkdir()
            r_clone_bad = await _send_async_command(
                server.socket_path,
                {
                    "id": "oc3",
                    "action": "open",
                    "session": "cw3",
                    "share": "cloned_pool",
                    "params": {
                        "url": "https://c3.test",
                        "clone_from": str(other_seed),
                    },
                },
            )
            assert isinstance(r_clone_bad, ErrorResponse)
            assert FLAG_CLONE_FROM in r_clone_bad.error
        finally:
            for s in ("w1", "w2", "w3", "cw1", "cw2"):
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": f"c_{s}", "action": "close", "session": s, "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_concurrent_shared_browser_launch_rejects_conflicting_peer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_counts: dict[str, int] = {}
        contexts: dict[str, _FakeContext] = {}
        _install_fake_browser_ops(
            monkeypatch,
            blocked_launch_browsers={"race"},
            launch_counts=launch_counts,
            contexts_by_browser=contexts,
        )
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            t1 = asyncio.create_task(
                _send_async_command(
                    server.socket_path,
                    {
                        "id": "o1",
                        "action": "open",
                        "session": "w1",
                        "share": "race",
                        "params": {"url": "https://w1.test", "locale": "en-US"},
                    },
                )
            )
            await asyncio.sleep(0.01)
            t2 = asyncio.create_task(
                _send_async_command(
                    server.socket_path,
                    {
                        "id": "o2",
                        "action": "open",
                        "session": "w2",
                        "share": "race",
                        "params": {"url": "https://w2.test", "locale": "fr-FR"},
                    },
                )
            )

            r1, r2 = await asyncio.gather(t1, t2)
            assert isinstance(r1, OkResponse)
            assert isinstance(r2, ErrorResponse)
            assert FLAG_LOCALE in r2.error
            assert launch_counts == {"race": 1}
            assert len(contexts["race"].pages) == 1

            ls = await _send_async_command(
                server.socket_path, {"id": "ls", "action": "sessions", "params": {}}
            )
            assert isinstance(ls, OkResponse) and ls.data is not None
            assert ls.data.sessions == [
                SessionInfo(name="w1", browser="race", shared=True)
            ]
        finally:
            _ = await _send_async_command(
                server.socket_path,
                {"id": "cw1", "action": "close", "session": "w1", "params": {}},
            )
            _ = await asyncio.wait_for(task, timeout=2.0)

    async def test_closing_browser_allows_relaunch_with_different_flags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        launch_configs: dict[str, BrowserLaunchConfig] = {}
        _install_fake_browser_ops(monkeypatch, launch_configs=launch_configs)
        server = _tmp_server(tmp_path)
        task = asyncio.create_task(server.serve(install_signals=False))
        await _wait_for_socket(server.socket_path)

        try:
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "ok",
                    "action": "open",
                    "session": "keeper",
                    "params": {"url": "https://keeper.test"},
                },
            )
            _ = await _send_async_command(
                server.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "w1",
                    "share": "pool",
                    "params": {"url": "https://one.test", "locale": "en-US"},
                },
            )
            assert launch_configs["pool"].locale == "en-US"

            _ = await _send_async_command(
                server.socket_path,
                {"id": "cw1", "action": "close", "session": "w1", "params": {}},
            )

            # Re-creating 'pool' after last Tenant closed accepts different flags.
            r_relaunch = await _send_async_command(
                server.socket_path,
                {
                    "id": "o2",
                    "action": "open",
                    "session": "w2",
                    "share": "pool",
                    "params": {
                        "url": "https://two.test",
                        "headless": False,
                        "locale": "ja-JP",
                    },
                },
            )
            assert isinstance(r_relaunch, OkResponse)
            assert launch_configs["pool"] == BrowserLaunchConfig(
                headless=False, locale="ja-JP"
            )
        finally:
            for s in ("keeper", "w2"):
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": f"c_{s}", "action": "close", "session": s, "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)
