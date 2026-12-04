import asyncio
import json
import os
import socket
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest

import camoufox_cli.server as server_mod
from camoufox_cli.models import (
    ErrorResponse,
    OkResponse,
    ResponseData,
    response_adapter,
)
from camoufox_cli.server import DaemonServer
from camoufox_cli.types import Tab


def _make_server(tmp_path: Path) -> DaemonServer:
    d = object.__new__(DaemonServer)
    d.socket_path = str(tmp_path / "camoufox.sock")
    d.pid_path = str(tmp_path / "camoufox.pid")
    open(d.socket_path, "w").close()
    with open(d.pid_path, "w") as f:
        _ = f.write("424242")
    return d


class TestCleanupStale:
    def test_permission_error_preserves_live_socket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        d = _make_server(tmp_path)
        monkeypatch.setattr(os, "kill", _raise(PermissionError))
        with pytest.raises(SystemExit):
            d._cleanup_stale()
        assert os.path.exists(d.socket_path)

    def test_live_process_aborts_and_preserves_socket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        d = _make_server(tmp_path)

        def _kill(pid: int, sig: int) -> None:
            del pid, sig

        monkeypatch.setattr(os, "kill", _kill)
        with pytest.raises(SystemExit):
            d._cleanup_stale()
        assert os.path.exists(d.socket_path)

    def test_dead_process_removes_stale_socket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        d = _make_server(tmp_path)
        monkeypatch.setattr(os, "kill", _raise(ProcessLookupError))
        d._cleanup_stale()
        assert not os.path.exists(d.socket_path)

    def test_corrupt_pid_file_removes_stale_socket(self, tmp_path: Path):
        d = _make_server(tmp_path)
        with open(d.pid_path, "w") as f:
            _ = f.write("not-a-pid")
        d._cleanup_stale()
        assert not os.path.exists(d.socket_path)


def _raise(exc: type[Exception]) -> Callable[[int, int], NoReturn]:
    def _kill(pid: int, sig: int) -> NoReturn:
        del pid, sig
        raise exc

    return _kill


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


def _inject_server(manager: FakeManager) -> DaemonServer:
    d = object.__new__(DaemonServer)
    d.manager = manager  # pyright: ignore[reportAttributeAccessIssue] - duck-typed test double
    d._last_tab_sig = None
    return d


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
        d = _inject_server(FakeManager(pages, tabs))

        resp = _ok()
        await d._inject_tab_changes(resp)

        assert resp.data is not None
        assert resp.data.tabs == tabs

    async def test_does_not_reinject_when_set_unchanged(self):
        pages = [object(), object()]
        d = _inject_server(FakeManager(pages, [_tab(0, True)]))

        first = _ok()
        await d._inject_tab_changes(first)
        assert first.data is not None and first.data.tabs is not None

        second = _ok()
        await d._inject_tab_changes(second)
        assert second.data is None or second.data.tabs is None

    async def test_skips_when_browser_not_running(self):
        d = _inject_server(FakeManager([], [], running=False))

        resp = _ok()
        await d._inject_tab_changes(resp)

        assert resp.data is None or resp.data.tabs is None

    async def test_skips_on_failed_response(self):
        pages = [object()]
        d = _inject_server(FakeManager(pages, [_tab(0, True)]))

        resp = ErrorResponse(id="r1", error="boom")
        await d._inject_tab_changes(resp)

        assert isinstance(resp, ErrorResponse)

    async def test_does_not_overwrite_handler_tab_list(self):
        """A tab command already carries its own list; injection must not clobber it."""
        pages = [object()]
        handler_tabs = [_tab(0, True, url="https://handler")]
        d = _inject_server(FakeManager(pages, [_tab(0, False)]))

        resp = _ok({"tabs": handler_tabs})
        await d._inject_tab_changes(resp)

        assert resp.data is not None
        assert resp.data.tabs == handler_tabs


class TestCloneLifecycle:
    async def test_clone_copies_then_cleans(self, tmp_path: Path):
        src = tmp_path / "source"
        src.mkdir()
        _ = (src / "cookies.sqlite").write_text("marker")
        server = DaemonServer(session="clonetest", clone_from=str(src))
        assert server._ephemeral_dir is not None
        server._clone_profile()
        assert (Path(server._ephemeral_dir) / "cookies.sqlite").read_text() == "marker"
        eph = server._ephemeral_dir
        await server._shutdown()
        assert not os.path.exists(eph)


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


def _tmp_server(tmp_path: Path, *, timeout: int = 60) -> DaemonServer:
    server = DaemonServer(session="async-test", timeout=timeout)
    server.socket_path = str(tmp_path / "daemon.sock")
    server.pid_path = str(tmp_path / "daemon.pid")
    return server


async def _wait_for_socket(sock_path: str) -> None:
    for _ in range(100):
        if os.path.exists(sock_path):
            return
        await asyncio.sleep(0.01)
    raise TimeoutError(f"Socket {sock_path} did not appear")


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
            server.socket_path, {"id": "c1", "action": "close", "params": {}}
        )
        assert resp.success is True
        await task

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
            close_resp = await _send_async_command(
                server.socket_path, {"id": "close", "action": "close", "params": {}}
            )
            assert close_resp.success is True
            await task

        assert not os.path.exists(server.socket_path)
        assert not os.path.exists(server.pid_path)

    async def test_idle_timeout_shuts_down_server(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(server_mod, "IDLE_CHECK_INTERVAL_SECONDS", 0.01)
        server = _tmp_server(tmp_path, timeout=0)
        task = asyncio.create_task(server.serve(install_signals=False))

        await asyncio.wait_for(task, timeout=2.0)

        assert not os.path.exists(server.socket_path)
        assert not os.path.exists(server.pid_path)

    async def test_concurrent_open_serializes_launch_and_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import camoufox_cli.commands as commands_mod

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
                del ms

            def locator(self, selector: str) -> _FakeLocator:
                del selector
                return _FakeLocator()

        class _FakeContext:
            def __init__(self, page: _FakePage) -> None:
                self.pages: list[_FakePage] = [page]

        server = _tmp_server(tmp_path)
        launch_calls = 0
        active_execs = 0
        max_concurrent_execs = 0

        fake_page = _FakePage()
        fake_ctx = _FakeContext(fake_page)

        async def _slow_launch(*, headless: bool = True) -> None:
            nonlocal launch_calls
            del headless
            launch_calls += 1
            await asyncio.sleep(0.05)
            server.manager._camoufox = object()  # pyright: ignore[reportAttributeAccessIssue]
            server.manager._context = fake_ctx  # pyright: ignore[reportAttributeAccessIssue]
            server.manager._page = fake_page  # pyright: ignore[reportAttributeAccessIssue]

        orig_execute = commands_mod.execute

        async def _spy_execute(
            manager: object, raw: dict[str, object], headless: bool | None = None
        ) -> object:
            nonlocal active_execs, max_concurrent_execs
            active_execs += 1
            max_concurrent_execs = max(max_concurrent_execs, active_execs)
            try:
                return await orig_execute(
                    manager,  # pyright: ignore[reportArgumentType]
                    raw,
                    headless=headless,
                )
            finally:
                active_execs -= 1

        monkeypatch.setattr(server.manager, "launch", _slow_launch)
        monkeypatch.setattr(server_mod, "execute", _spy_execute)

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
                            "params": {"url": f"https://example.com/{i}"},
                        },
                    )
                    for i in range(5)
                ]
            )
            assert all(isinstance(r, OkResponse) for r in responses)
            assert launch_calls == 1
            assert max_concurrent_execs == 1
        finally:
            _ = await _send_async_command(
                server.socket_path, {"id": "close", "action": "close", "params": {}}
            )
            await task
