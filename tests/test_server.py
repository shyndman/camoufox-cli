import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace

import pytest

import camoufox_cli.commands as commands_mod
import camoufox_cli.server as server_mod
from camoufox_cli.browser import BrowserManager
from camoufox_cli.models import (
    CloseCommand,
    Command,
    ErrorResponse,
    OkResponse,
    OpenCommand,
    Response,
    ResponseData,
    response_adapter,
)
from camoufox_cli.protocol import error_response, ok_response
from camoufox_cli.server import DaemonServer, SessionState
from camoufox_cli.types import BrowserLaunchConfig, Tab


class FakeManager:
    def __init__(
        self, pages: list[object], tabs: list[Tab], running: bool = True
    ) -> None:
        self._pages: list[object] = pages
        self._tabs: list[Tab] = tabs
        self._running: bool = running

    @property
    def is_running(self) -> bool:
        return self._running

    def get_context(self) -> SimpleNamespace:
        if not self._running:
            raise RuntimeError("Browser not launched.")
        return SimpleNamespace(pages=self._pages)

    async def get_tabs(self) -> list[Tab]:
        return self._tabs


def _session_state(name: str, manager: FakeManager) -> SessionState:
    return SessionState(
        name=name,
        browser_id=name,
        manager=manager,  # pyright: ignore[reportArgumentType] - duck-typed test double
        timeout_s=60,
    )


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
        d = DaemonServer()
        state = _session_state("s1", FakeManager(pages, tabs))

        resp = _ok()
        await d._inject_tab_changes(state, resp)

        assert resp.data is not None
        assert resp.data.tabs == tabs

    async def test_does_not_reinject_when_set_unchanged(self):
        pages = [object(), object()]
        d = DaemonServer()
        state = _session_state("s1", FakeManager(pages, [_tab(0, True)]))

        first = _ok()
        await d._inject_tab_changes(state, first)
        assert first.data is not None and first.data.tabs is not None

        second = _ok()
        await d._inject_tab_changes(state, second)
        assert second.data is None or second.data.tabs is None

    async def test_tracks_sessions_independently(self):
        d = DaemonServer()
        s1 = _session_state("s1", FakeManager([object()], [_tab(0, True, "https://1")]))
        s2 = _session_state("s2", FakeManager([object()], [_tab(0, True, "https://2")]))

        r1 = _ok()
        r2 = _ok()
        await d._inject_tab_changes(s1, r1)
        await d._inject_tab_changes(s2, r2)

        assert r1.data is not None and r1.data.tabs is not None
        assert r2.data is not None and r2.data.tabs is not None
        assert r1.data.tabs[0]["url"] == "https://1"
        assert r2.data.tabs[0]["url"] == "https://2"

    async def test_skips_when_browser_not_running(self):
        d = DaemonServer()
        state = _session_state("s1", FakeManager([], [], running=False))

        resp = _ok()
        await d._inject_tab_changes(state, resp)

        assert resp.data is None or resp.data.tabs is None

    async def test_skips_on_failed_response(self):
        d = DaemonServer()
        state = _session_state("s1", FakeManager([object()], [_tab(0, True)]))

        resp = ErrorResponse(id="r1", error="boom")
        await d._inject_tab_changes(state, resp)

        assert isinstance(resp, ErrorResponse)

    async def test_does_not_overwrite_handler_tab_list(self):
        """A tab command already carries its own list; injection must not clobber it."""
        pages = [object()]
        handler_tabs = [_tab(0, True, url="https://handler")]
        d = DaemonServer()
        state = _session_state("s1", FakeManager(pages, [_tab(0, False)]))

        resp = _ok({"tabs": handler_tabs})
        await d._inject_tab_changes(state, resp)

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


def _install_fake_browser_ops(
    monkeypatch: pytest.MonkeyPatch,
    *,
    launch_configs: dict[str, BrowserLaunchConfig] | None = None,
    blocked_launch_sessions: set[str] | None = None,
    fail_once_sessions: set[str] | None = None,
    slow_action_delay: float = 0.0,
    slow_session: str | None = None,
    active_counter: dict[str, int] | None = None,
    max_concurrent_by_session: dict[str, int] | None = None,
    launch_counts: dict[str, int] | None = None,
) -> None:
    """Patch BrowserManager launch/close and command execution for unit tests."""

    class _FakeLocator:
        async def aria_snapshot(self, *, mode: str = "default") -> str:
            del mode
            return '- heading "Hi" [ref=e1]'

    class _FakePage:
        url: str = "https://example.com"

        def on(self, event: str, fn: object) -> None:
            del event, fn

        def remove_listener(self, event: str, fn: object) -> None:
            del event, fn

        async def goto(self, url: str, *, wait_until: str = "load") -> None:
            del wait_until
            self.url = url

        async def title(self) -> str:
            return "Example"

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
        def __init__(self, page: _FakePage) -> None:
            self.pages: list[_FakePage] = [page]

    async def _fake_launch(
        self: BrowserManager,
        config: BrowserLaunchConfig | None = None,
        *,
        headless: bool = True,
    ) -> None:
        async with self._launch_lock:
            if self._camoufox is not None:
                return
            effective = config or BrowserLaunchConfig(headless=headless)
            if launch_counts is not None:
                launch_counts[self.session] = launch_counts.get(self.session, 0) + 1
            if fail_once_sessions and self.session in fail_once_sessions:
                fail_once_sessions.remove(self.session)
                raise RuntimeError(f"Simulated launch failure for {self.session}")
            if blocked_launch_sessions and self.session in blocked_launch_sessions:
                await asyncio.sleep(0.05)
            page = _FakePage()
            ctx = _FakeContext(page)
            self._camoufox = object()  # pyright: ignore[reportAttributeAccessIssue]
            self._context = ctx  # pyright: ignore[reportAttributeAccessIssue]
            self._page = page  # pyright: ignore[reportAttributeAccessIssue]
            self._launch_config = effective
            if launch_configs is not None:
                launch_configs[self.session] = effective

    async def _fake_close(self: BrowserManager) -> None:
        async with self._launch_lock:
            self._camoufox = None
            self._context = None
            self._page = None
            self._launch_config = None

    monkeypatch.setattr(BrowserManager, "launch", _fake_launch)
    monkeypatch.setattr(BrowserManager, "close", _fake_close)

    orig_execute = commands_mod.execute_command

    async def _spy_execute(manager: BrowserManager, command: Command) -> Response:
        sess = manager.session
        if active_counter is not None and max_concurrent_by_session is not None:
            active_counter[sess] = active_counter.get(sess, 0) + 1
            max_concurrent_by_session[sess] = max(
                max_concurrent_by_session.get(sess, 0), active_counter[sess]
            )
        try:
            if isinstance(command, OpenCommand):
                if not manager.is_running:
                    cfg = BrowserLaunchConfig(
                        headless=command.params.headless,
                        persistent=command.params.persistent,
                        proxy=command.params.proxy,
                        geoip=command.params.geoip,
                        locale=command.params.locale,
                        clone_from=command.params.clone_from,
                    )
                    await manager.launch(config=cfg)
                _ = await manager.get_page().goto(command.params.url)
                return ok_response(
                    command.id, {"url": command.params.url, "title": "Example"}
                )
            if isinstance(command, CloseCommand):
                await manager.close()
                return ok_response(command.id, {"closed": True})
            if (
                slow_action_delay > 0
                and slow_session is not None
                and sess == slow_session
            ):
                await asyncio.sleep(slow_action_delay)
            return await orig_execute(manager, command)
        except Exception as e:
            return error_response(command.id, str(e))
        finally:
            if active_counter is not None:
                active_counter[sess] -= 1

    monkeypatch.setattr(server_mod, "execute_command", _spy_execute)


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
        ) -> asyncio.Server:
            recorded_backlogs.append(backlog)
            return await orig_start_unix_server(
                client_connected_cb, path=path, backlog=backlog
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
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server_mod, "IDLE_CHECK_INTERVAL_SECONDS", 0.01)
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
            blocked_launch_sessions={"default"},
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
            assert sess_resp.data.sessions == ["fast", "slow"]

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
        monkeypatch.setattr(server_mod, "IDLE_CHECK_INTERVAL_SECONDS", 0.02)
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
            assert sess_resp.data.sessions == ["keeper"]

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
        _install_fake_browser_ops(monkeypatch, fail_once_sessions={"flaky"})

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
        monkeypatch.setattr(server_mod, "IDLE_CHECK_INTERVAL_SECONDS", 0.02)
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
            assert sess_resp.data.sessions == ["keeper"]
        finally:
            if not task.done():
                _ = await _send_async_command(
                    server.socket_path,
                    {"id": "c", "action": "close", "session": "keeper", "params": {}},
                )
            _ = await asyncio.wait_for(task, timeout=2.0)
