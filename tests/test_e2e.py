"""End-to-end tests exercising daemon server + socket protocol + real browser."""

import contextlib
import json
import os
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from camoufox_cli.models import (
    ErrorResponse,
    OkResponse,
    Response,
    ResponseData,
    SessionInfo,
    response_adapter,
)
from camoufox_cli.server import DaemonServer
from camoufox_cli.types import resolve_runtime_paths

FIXTURE_URL = "file://" + os.path.join(os.path.dirname(__file__), "fixture.html")


def send_command(sock_path: str, cmd: dict[str, object]) -> Response:
    """Send a JSON command over Unix socket and return the parsed response."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(sock_path)
    s.sendall((json.dumps(cmd) + "\n").encode())
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
        if b"\n" in data:
            break
    s.close()
    return response_adapter.validate_json(data.decode().strip())


def wait_for_socket(path: str, timeout: float = 10.0) -> None:
    """Wait until socket file appears."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            return
        time.sleep(0.1)
    raise TimeoutError(f"Socket {path} not found after {timeout}s")


def _start_daemon_thread(server: DaemonServer) -> None:
    """Start DaemonServer in a thread, skipping signal handlers (main-thread only)."""
    server.start(install_signals=False)


@pytest.fixture(scope="module")
def daemon(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Start a DaemonServer in a background thread for all e2e tests."""
    runtime_dir = str(tmp_path_factory.mktemp("e2e-daemon"))
    paths = resolve_runtime_paths(runtime_dir)
    server = DaemonServer(runtime_dir=runtime_dir, default_timeout_s=300)
    thread = threading.Thread(target=_start_daemon_thread, args=(server,), daemon=True)
    thread.start()
    wait_for_socket(paths.socket_path)

    # Open fixture page
    resp = send_command(
        paths.socket_path,
        {
            "id": "setup",
            "action": "open",
            "params": {"url": FIXTURE_URL},
        },
    )
    assert resp.success is True

    yield paths.socket_path

    # Shut down daemon
    with contextlib.suppress(Exception):
        _ = send_command(
            paths.socket_path, {"id": "teardown", "action": "close", "params": {}}
        )
    thread.join(timeout=10)


def cmd(
    sock_path: str, action: str, params: dict[str, object] | None = None, id: str = "r1"
) -> Response:
    """Shorthand for send_command."""
    return send_command(sock_path, {"id": id, "action": action, "params": params or {}})


def ok(resp: Response) -> OkResponse:
    """Assert the response succeeded and return it narrowed to OkResponse."""
    assert isinstance(resp, OkResponse)
    return resp


def data(resp: Response) -> ResponseData:
    """Assert the response succeeded with a data payload and return it."""
    okresp = ok(resp)
    assert okresp.data is not None
    return okresp.data


def find_ref(snapshot_text: str, role: str) -> str:
    """Extract first ref for a given role from snapshot text."""
    for line in snapshot_text.split("\n"):
        if f"- {role}" in line and "[ref=" in line:
            start = line.index("[ref=") + 5
            end = line.index("]", start)
            return "@" + line[start:end]
    raise ValueError(f"No ref found for role '{role}' in snapshot")


def _snapshot_ref(sock_path: str, role: str) -> str:
    """Snapshot and extract the first ref for ``role``."""
    snapshot = data(cmd(sock_path, "snapshot")).snapshot
    assert snapshot is not None
    return find_ref(snapshot, role)


@pytest.mark.integration
class TestE2E:
    """E2E tests: daemon server + Unix socket + real browser."""

    def test_open_returns_url_and_title(self, daemon: str):
        url = data(cmd(daemon, "url")).url
        assert url is not None
        assert "fixture.html" in url

        assert data(cmd(daemon, "title")).title == "Test Fixture"

    def test_snapshot_has_refs(self, daemon: str):
        snapshot = data(cmd(daemon, "snapshot")).snapshot
        assert snapshot is not None
        assert "[ref=" in snapshot

    def test_fill_textbox(self, daemon: str):
        ref = _snapshot_ref(daemon, "textbox")

        assert ok(cmd(daemon, "fill", {"ref": ref, "text": "E2E-Alice"})).success

        resp = data(
            cmd(daemon, "eval", {"expression": "document.getElementById('name').value"})
        )
        assert resp.result == "E2E-Alice"

    def test_click_button(self, daemon: str):
        ref = _snapshot_ref(daemon, "button")

        assert ok(cmd(daemon, "click", {"ref": ref})).success

        resp = data(
            cmd(
                daemon,
                "eval",
                {"expression": "document.getElementById('output').textContent"},
            )
        )
        assert resp.result == "clicked"

    def test_click_js_anchor_fires_handler(self, daemon: str):
        # Regression for #2: clicking a JS-driven <a href="#"> must fire its
        # onclick handler instead of navigating via goto and skipping it.
        js_page = (
            "data:text/html,"
            "<a id='lnk' href='%23' onclick=\""
            "document.getElementById('out').textContent='clicked'\">go</a>"
            "<p id='out'>ready</p>"
        )
        assert ok(cmd(daemon, "open", {"url": js_page})).success

        ref = _snapshot_ref(daemon, "link")
        assert ok(cmd(daemon, "click", {"ref": ref})).success

        resp = data(
            cmd(
                daemon,
                "eval",
                {"expression": "document.getElementById('out').textContent"},
            )
        )
        assert resp.result == "clicked"

        # Restore fixture for subsequent tests.
        _ = cmd(daemon, "open", {"url": FIXTURE_URL})

    def test_select_dropdown(self, daemon: str):
        ref = _snapshot_ref(daemon, "combobox")

        assert ok(cmd(daemon, "select", {"ref": ref, "value": "Green"})).success

        resp = data(
            cmd(
                daemon, "eval", {"expression": "document.getElementById('color').value"}
            )
        )
        assert resp.result == "green"

    def test_check_uncheck(self, daemon: str):
        ref = _snapshot_ref(daemon, "checkbox")

        # Check
        assert ok(cmd(daemon, "check", {"ref": ref})).success
        resp = data(
            cmd(
                daemon,
                "eval",
                {"expression": "document.getElementById('agree').checked"},
            )
        )
        assert resp.result is True

        # Uncheck
        assert ok(cmd(daemon, "check", {"ref": ref})).success
        resp = data(
            cmd(
                daemon,
                "eval",
                {"expression": "document.getElementById('agree').checked"},
            )
        )
        assert resp.result is False

    def test_scroll(self, daemon: str):
        assert ok(cmd(daemon, "scroll", {"direction": "down", "amount": 100})).success

    def test_wait_ms(self, daemon: str):
        assert ok(cmd(daemon, "wait", {"ms": 50})).success

    def test_press_key(self, daemon: str):
        # Take snapshot and focus textbox first
        ref = _snapshot_ref(daemon, "textbox")
        _ = cmd(daemon, "click", {"ref": ref})

        assert ok(cmd(daemon, "press", {"key": "Tab"})).success

    def test_back_forward(self, daemon: str):
        # Navigate to a second page (use data: URI since about:blank may fail)
        assert ok(cmd(daemon, "open", {"url": "data:text/html,<h1>Page2</h1>"})).success

        # Go back to fixture
        url = data(cmd(daemon, "back")).url
        assert url is not None
        assert "fixture.html" in url

        # Go forward
        assert ok(cmd(daemon, "forward")).success

        # Navigate back to fixture for subsequent tests
        _ = cmd(daemon, "open", {"url": FIXTURE_URL})

    def test_tabs(self, daemon: str):
        tabs = data(cmd(daemon, "tabs")).tabs
        assert tabs is not None
        assert len(tabs) >= 1
        assert any(t["active"] for t in tabs)

    def test_cookies(self, daemon: str):
        assert data(cmd(daemon, "cookies", {"op": "list"})).cookies is not None

    def test_close_shuts_down_daemon(self, tmp_path: Path):
        """Close command on last Browser shuts down the daemon immediately."""
        paths = resolve_runtime_paths(str(tmp_path))
        server = DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=300)
        thread = threading.Thread(
            target=_start_daemon_thread, args=(server,), daemon=True
        )
        thread.start()
        wait_for_socket(paths.socket_path)

        assert ok(
            send_command(
                paths.socket_path,
                {
                    "id": "o1",
                    "action": "open",
                    "session": "only",
                    "params": {"url": FIXTURE_URL},
                },
            )
        ).success

        resp = send_command(
            paths.socket_path,
            {"id": "r1", "action": "close", "session": "only", "params": {}},
        )
        assert resp.success is True

        thread.join(timeout=10)
        assert not thread.is_alive()
        assert not os.path.exists(paths.socket_path)
        assert not os.path.exists(paths.pid_path)
        assert os.path.exists(paths.lock_path)

    def test_concurrent_standalone_sessions_isolated_and_nonblocking(
        self, tmp_path: Path
    ):
        """Two Standalone Sessions run concurrently with isolated cookies/DOM."""
        paths = resolve_runtime_paths(str(tmp_path))
        server = DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=300)
        thread = threading.Thread(
            target=_start_daemon_thread, args=(server,), daemon=True
        )
        thread.start()
        wait_for_socket(paths.socket_path)

        try:
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "oa",
                        "action": "open",
                        "session": "session-a",
                        "params": {"url": FIXTURE_URL},
                    },
                )
            ).success
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ob",
                        "action": "open",
                        "session": "session-b",
                        "params": {"url": "data:text/html,<h1>SessionB</h1>"},
                    },
                )
            ).success

            sessions = data(
                send_command(
                    paths.socket_path, {"id": "ls", "action": "sessions", "params": {}}
                )
            ).sessions
            assert sessions == [
                SessionInfo(name="session-a", browser="session-a", shared=False),
                SessionInfo(name="session-b", browser="session-b", shared=False),
            ]

            # Verify DOM & localStorage isolation between Standalone Sessions.
            _ = ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "seta",
                        "action": "eval",
                        "session": "session-a",
                        "params": {"expression": "window.__tag = 'A'"},
                    },
                )
            )
            tag_b = data(
                send_command(
                    paths.socket_path,
                    {
                        "id": "getb",
                        "action": "eval",
                        "session": "session-b",
                        "params": {"expression": "window.__tag || null"},
                    },
                )
            ).result
            assert tag_b is None

            # Verify non-blocking execution: slow wait on session-a does not
            # block session-b.
            wait_results: list[Response] = []

            def _slow_wait() -> None:
                wait_results.append(
                    send_command(
                        paths.socket_path,
                        {
                            "id": "wa",
                            "action": "wait",
                            "session": "session-a",
                            "params": {"ms": 1500},
                        },
                    )
                )

            wait_thread = threading.Thread(target=_slow_wait)
            t0 = time.monotonic()
            wait_thread.start()
            time.sleep(0.1)

            fast_resp = send_command(
                paths.socket_path,
                {"id": "fb", "action": "title", "session": "session-b", "params": {}},
            )
            fast_elapsed = time.monotonic() - t0
            assert ok(fast_resp).success
            assert fast_elapsed < 1.0

            wait_thread.join(timeout=10)
            assert len(wait_results) == 1
            assert ok(wait_results[0]).success
        finally:
            with contextlib.suppress(Exception):
                _ = send_command(
                    paths.socket_path,
                    {
                        "id": "ca",
                        "action": "close",
                        "session": "session-a",
                        "params": {},
                    },
                )
            with contextlib.suppress(Exception):
                _ = send_command(
                    paths.socket_path,
                    {
                        "id": "cb",
                        "action": "close",
                        "session": "session-b",
                        "params": {},
                    },
                )
            thread.join(timeout=10)

    def test_per_session_idle_timeout_e2e(self, tmp_path: Path):
        """Idle Standalone Session times out without disturbing sibling Session."""
        paths = resolve_runtime_paths(str(tmp_path))
        server = DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=300)
        thread = threading.Thread(
            target=_start_daemon_thread, args=(server,), daemon=True
        )
        thread.start()
        wait_for_socket(paths.socket_path)

        try:
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "os",
                        "action": "open",
                        "session": "short",
                        "params": {"url": FIXTURE_URL, "timeout": 2},
                    },
                )
            ).success
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ol",
                        "action": "open",
                        "session": "long",
                        "params": {"url": FIXTURE_URL, "timeout": 60},
                    },
                )
            ).success

            # Wait for 'short' to exceed its 2s idle timeout and be reaped.
            deadline = time.monotonic() + 8.0
            sessions: list[SessionInfo] | None = None
            expected = [SessionInfo(name="long", browser="long", shared=False)]
            while time.monotonic() < deadline:
                sessions = data(
                    send_command(
                        paths.socket_path,
                        {"id": "ls", "action": "sessions", "params": {}},
                    )
                ).sessions
                if sessions == expected:
                    break
                time.sleep(0.25)

            assert sessions == expected
            assert thread.is_alive()

            # Sibling 'long' continues working normally.
            assert (
                data(
                    send_command(
                        paths.socket_path,
                        {
                            "id": "tl",
                            "action": "title",
                            "session": "long",
                            "params": {},
                        },
                    )
                ).title
                == "Test Fixture"
            )

            # Closing 'long' (last Browser) shuts down daemon immediately.
            assert ok(
                send_command(
                    paths.socket_path,
                    {"id": "cl", "action": "close", "session": "long", "params": {}},
                )
            ).success
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert not os.path.exists(paths.socket_path)
            assert not os.path.exists(paths.pid_path)
            assert os.path.exists(paths.lock_path)
        finally:
            if thread.is_alive():
                with contextlib.suppress(Exception):
                    _ = send_command(
                        paths.socket_path,
                        {
                            "id": "cl2",
                            "action": "close",
                            "session": "long",
                            "params": {},
                        },
                    )
                thread.join(timeout=10)

    def test_shared_browser_tenant_sessions_e2e(self, tmp_path: Path):
        """Tenant Sessions share one Browser while isolating Tabs, refs, history."""
        paths = resolve_runtime_paths(str(tmp_path))
        server = DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=300)
        thread = threading.Thread(
            target=_start_daemon_thread, args=(server,), daemon=True
        )
        thread.start()
        wait_for_socket(paths.socket_path)

        cookies_file = tmp_path / "cookies.json"
        _ = cookies_file.write_text(
            json.dumps(
                [
                    {
                        "name": "shared_tok",
                        "value": "abc123",
                        "domain": "shared.example.test",
                        "path": "/",
                    }
                ]
            )
        )

        try:
            # 1. First Tenant Session auto-starts Shared Browser with no phantom Tab.
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ow1",
                        "action": "open",
                        "session": "w1",
                        "share": "pool",
                        "params": {"url": FIXTURE_URL},
                    },
                )
            ).success
            shared_ctx = server.registry._shared_browsers["pool"].browser.get_context()
            assert len(shared_ctx.pages) == 1

            # 2. Second Tenant Session joins same Shared Browser.
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ow2",
                        "action": "open",
                        "session": "w2",
                        "share": "pool",
                        "params": {
                            "url": (
                                "data:text/html,<title>Worker2</title>"
                                "<h1>Worker2</h1><button>W2Btn</button>"
                            )
                        },
                    },
                )
            ).success
            assert len(shared_ctx.pages) == 2

            # 3. sessions reports Tenant membership.
            ls = data(
                send_command(
                    paths.socket_path, {"id": "ls", "action": "sessions", "params": {}}
                )
            ).sessions
            assert ls == [
                SessionInfo(name="w1", browser="pool", shared=True),
                SessionInfo(name="w2", browser="pool", shared=True),
            ]

            # 4. Shared cookie jar across Tenant Sessions.
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ci",
                        "action": "cookies",
                        "session": "w1",
                        "params": {"op": "import", "path": str(cookies_file)},
                    },
                )
            ).success
            w2_cookies = data(
                send_command(
                    paths.socket_path,
                    {
                        "id": "cl",
                        "action": "cookies",
                        "session": "w2",
                        "params": {"op": "list"},
                    },
                )
            ).cookies
            assert w2_cookies is not None
            assert any(
                c.get("name") == "shared_tok" and c.get("value") == "abc123"
                for c in w2_cookies
            )

            # 5. Isolated Tabs, @refs, and navigation history.
            tabs_w1 = data(
                send_command(
                    paths.socket_path,
                    {"id": "tw1", "action": "tabs", "session": "w1", "params": {}},
                )
            ).tabs
            tabs_w2 = data(
                send_command(
                    paths.socket_path,
                    {"id": "tw2", "action": "tabs", "session": "w2", "params": {}},
                )
            ).tabs
            assert tabs_w1 is not None and len(tabs_w1) == 1
            assert tabs_w2 is not None and len(tabs_w2) == 1
            assert tabs_w1[0]["title"] == "Test Fixture"
            assert tabs_w2[0]["title"] == "Worker2"

            sw_err = send_command(
                paths.socket_path,
                {
                    "id": "sw1",
                    "action": "switch",
                    "session": "w1",
                    "params": {"index": 1},
                },
            )
            assert isinstance(sw_err, ErrorResponse)

            snap_w1 = data(
                send_command(
                    paths.socket_path,
                    {"id": "sn1", "action": "snapshot", "session": "w1", "params": {}},
                )
            ).snapshot
            snap_w2 = data(
                send_command(
                    paths.socket_path,
                    {"id": "sn2", "action": "snapshot", "session": "w2", "params": {}},
                )
            ).snapshot
            assert snap_w1 is not None and snap_w2 is not None
            btn_w2 = find_ref(snap_w2, "button")
            assert (
                data(
                    send_command(
                        paths.socket_path,
                        {
                            "id": "tx2",
                            "action": "text",
                            "session": "w2",
                            "params": {"target": btn_w2},
                        },
                    )
                ).text
                == "W2Btn"
            )

            # History isolation: navigate w1 and go back; w2 remains unchanged.
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ow1b",
                        "action": "open",
                        "session": "w1",
                        "share": "pool",
                        "params": {"url": "data:text/html,<title>W1Page2</title>"},
                    },
                )
            ).success
            assert (
                data(
                    send_command(
                        paths.socket_path,
                        {"id": "bk1", "action": "back", "session": "w1", "params": {}},
                    )
                ).title
                == "Test Fixture"
            )
            assert (
                data(
                    send_command(
                        paths.socket_path,
                        {"id": "t2", "action": "title", "session": "w2", "params": {}},
                    )
                ).title
                == "Worker2"
            )

            # 6. Namespace collisions & pageless non-open commands fail loudly.
            assert isinstance(
                send_command(
                    paths.socket_path,
                    {
                        "id": "col1",
                        "action": "open",
                        "session": "pool",
                        "params": {"url": FIXTURE_URL},
                    },
                ),
                ErrorResponse,
            )
            assert isinstance(
                send_command(
                    paths.socket_path,
                    {
                        "id": "col2",
                        "action": "url",
                        "session": "w1",
                        "share": "other",
                        "params": {},
                    },
                ),
                ErrorResponse,
            )
            assert isinstance(
                send_command(
                    paths.socket_path,
                    {
                        "id": "pg1",
                        "action": "url",
                        "session": "pageless",
                        "share": "pool",
                        "params": {},
                    },
                ),
                ErrorResponse,
            )
            assert (
                len(
                    data(
                        send_command(
                            paths.socket_path,
                            {"id": "ls2", "action": "sessions", "params": {}},
                        )
                    ).sessions
                    or []
                )
                == 2
            )

            # 7. Concurrent non-blocking execution across w1 and w2 on Shared Browser.
            wait_results: list[Response] = []

            def _slow_wait() -> None:
                wait_results.append(
                    send_command(
                        paths.socket_path,
                        {
                            "id": "ww1",
                            "action": "wait",
                            "session": "w1",
                            "params": {"ms": 1500},
                        },
                    )
                )

            wait_thread = threading.Thread(target=_slow_wait)
            t0 = time.monotonic()
            wait_thread.start()
            time.sleep(0.1)

            fast_resp = send_command(
                paths.socket_path,
                {"id": "ft2", "action": "title", "session": "w2", "params": {}},
            )
            fast_elapsed = time.monotonic() - t0
            assert ok(fast_resp).success
            assert fast_elapsed < 1.0
            wait_thread.join(timeout=10)
            assert len(wait_results) == 1 and ok(wait_results[0]).success

            # 8. close-tab on w1's last Tab removes w1 cleanly; w2 stays alive.
            assert ok(
                send_command(
                    paths.socket_path,
                    {"id": "ct1", "action": "close-tab", "session": "w1", "params": {}},
                )
            ).success
            assert len(shared_ctx.pages) == 1
            assert data(
                send_command(
                    paths.socket_path,
                    {"id": "ls3", "action": "sessions", "params": {}},
                )
            ).sessions == [SessionInfo(name="w2", browser="pool", shared=True)]

            # 9. Closing last Tenant Session closes Shared Browser & shuts down daemon.
            assert ok(
                send_command(
                    paths.socket_path,
                    {"id": "cw2", "action": "close", "session": "w2", "params": {}},
                )
            ).success
            thread.join(timeout=10)
            assert not thread.is_alive()
            assert not os.path.exists(paths.socket_path)
            assert not os.path.exists(paths.pid_path)
        finally:
            if thread.is_alive():
                for sess in ("w1", "w2"):
                    with contextlib.suppress(Exception):
                        _ = send_command(
                            paths.socket_path,
                            {
                                "id": f"c_{sess}",
                                "action": "close",
                                "session": sess,
                                "params": {},
                            },
                        )
                thread.join(timeout=10)

    def test_shared_browser_idle_timeout_e2e(self, tmp_path: Path):
        """Idle Tenant Session times out without closing peer or Shared Browser."""
        paths = resolve_runtime_paths(str(tmp_path))
        server = DaemonServer(runtime_dir=str(tmp_path), default_timeout_s=300)
        thread = threading.Thread(
            target=_start_daemon_thread, args=(server,), daemon=True
        )
        thread.start()
        wait_for_socket(paths.socket_path)

        try:
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "os",
                        "action": "open",
                        "session": "short",
                        "share": "pool",
                        "params": {"url": FIXTURE_URL, "timeout": 2},
                    },
                )
            ).success
            assert ok(
                send_command(
                    paths.socket_path,
                    {
                        "id": "ol",
                        "action": "open",
                        "session": "long",
                        "share": "pool",
                        "params": {"url": FIXTURE_URL, "timeout": 60},
                    },
                )
            ).success

            deadline = time.monotonic() + 8.0
            sessions: list[SessionInfo] | None = None
            expected = [SessionInfo(name="long", browser="pool", shared=True)]
            while time.monotonic() < deadline:
                sessions = data(
                    send_command(
                        paths.socket_path,
                        {"id": "ls", "action": "sessions", "params": {}},
                    )
                ).sessions
                if sessions == expected:
                    break
                time.sleep(0.25)

            assert sessions == expected
            assert thread.is_alive()
            shared_ctx = server.registry._shared_browsers["pool"].browser.get_context()
            assert len(shared_ctx.pages) == 1
            assert (
                data(
                    send_command(
                        paths.socket_path,
                        {
                            "id": "tl",
                            "action": "title",
                            "session": "long",
                            "params": {},
                        },
                    )
                ).title
                == "Test Fixture"
            )

            assert ok(
                send_command(
                    paths.socket_path,
                    {"id": "cl", "action": "close", "session": "long", "params": {}},
                )
            ).success
            thread.join(timeout=10)
            assert not thread.is_alive()
        finally:
            if thread.is_alive():
                with contextlib.suppress(Exception):
                    _ = send_command(
                        paths.socket_path,
                        {
                            "id": "cl2",
                            "action": "close",
                            "session": "long",
                            "params": {},
                        },
                    )
                thread.join(timeout=10)
