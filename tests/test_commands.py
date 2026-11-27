"""Tests for command dispatch and execution logic."""

import os
from pathlib import Path

import pytest

from camoufox_cli.browser import BrowserManager
from camoufox_cli.commands import execute
from camoufox_cli.models import OkResponse

FIXTURE_URL = "file://" + os.path.join(os.path.dirname(__file__), "fixture.html")


class TestDispatch:
    """Test command dispatch without browser (error paths)."""

    manager: BrowserManager = BrowserManager()

    def setup_method(self):
        self.manager = BrowserManager()

    def test_unknown_action(self):
        resp = execute(
            self.manager, {"id": "r1", "action": "nonexistent", "params": {}}
        )
        assert resp.success is False
        assert "Unknown action" in resp.error

    def test_missing_action(self):
        resp = execute(self.manager, {"id": "r1", "params": {}})
        assert resp.success is False
        assert "Unknown action" in resp.error

    def test_preserves_command_id(self):
        resp = execute(self.manager, {"id": "test-123", "action": "nonexistent"})
        assert resp.id == "test-123"

    def test_default_id(self):
        resp = execute(self.manager, {"action": "nonexistent"})
        assert resp.id == "?"


class TestCommandValidation:
    """Test parameter validation without launching browser."""

    manager: BrowserManager = BrowserManager()

    def setup_method(self):
        self.manager = BrowserManager()

    def test_open_missing_url(self):
        resp = execute(self.manager, {"id": "r1", "action": "open", "params": {}})
        assert resp.success is False
        assert "url" in resp.error.lower()

    def test_click_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "click", "params": {}})
        assert resp.success is False
        assert "ref" in resp.error.lower()

    def test_fill_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "fill", "params": {}})
        assert resp.success is False
        assert "ref" in resp.error.lower()

    def test_type_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "type", "params": {}})
        assert resp.success is False

    def test_select_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "select", "params": {}})
        assert resp.success is False

    def test_check_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "check", "params": {}})
        assert resp.success is False

    def test_hover_missing_ref(self):
        resp = execute(self.manager, {"id": "r1", "action": "hover", "params": {}})
        assert resp.success is False

    def test_press_missing_key(self):
        resp = execute(self.manager, {"id": "r1", "action": "press", "params": {}})
        assert resp.success is False
        assert "key" in resp.error.lower()

    def test_text_missing_target(self):
        resp = execute(self.manager, {"id": "r1", "action": "text", "params": {}})
        assert resp.success is False

    def test_eval_missing_expression(self):
        resp = execute(self.manager, {"id": "r1", "action": "eval", "params": {}})
        assert resp.success is False

    def test_wait_missing_params(self):
        """wait with no params fails (param validation or no browser)."""
        resp = execute(self.manager, {"id": "r1", "action": "wait", "params": {}})
        assert resp.success is False

    def test_switch_missing_index(self):
        resp = execute(self.manager, {"id": "r1", "action": "switch", "params": {}})
        assert resp.success is False

    def test_pdf_missing_path(self):
        resp = execute(self.manager, {"id": "r1", "action": "pdf", "params": {}})
        assert resp.success is False
        assert "path" in resp.error.lower()


class TestBrowserNotLaunched:
    """Test commands that require browser when none is running."""

    manager: BrowserManager = BrowserManager()

    def setup_method(self):
        self.manager = BrowserManager()

    def test_snapshot_fails(self):
        resp = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        assert resp.success is False
        assert "not launched" in resp.error.lower()

    def test_url_fails(self):
        resp = execute(self.manager, {"id": "r1", "action": "url", "params": {}})
        assert resp.success is False

    def test_title_fails(self):
        resp = execute(self.manager, {"id": "r1", "action": "title", "params": {}})
        assert resp.success is False

    def test_tabs_fails(self):
        resp = execute(self.manager, {"id": "r1", "action": "tabs", "params": {}})
        assert resp.success is False

    def test_scroll_fails(self):
        resp = execute(
            self.manager,
            {"id": "r1", "action": "scroll", "params": {"direction": "down"}},
        )
        assert resp.success is False

    def test_close_succeeds(self):
        """Close on non-running browser should succeed silently."""
        resp = execute(self.manager, {"id": "r1", "action": "close", "params": {}})
        assert resp.success is True


class TestBrowserIntegration:
    """Integration tests that launch a real Camoufox browser.

    These tests are slower and require camoufox to be installed.
    Mark with 'integration' to allow skipping in CI.
    """

    manager: BrowserManager = BrowserManager()

    @pytest.fixture(autouse=True)
    def setup_browser(self):
        self.manager = BrowserManager()
        yield
        self.manager.close()

    @pytest.mark.integration
    def test_open_and_navigate(self):
        resp = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.url is not None
        assert "example.com" in resp.data.url
        assert resp.data.title != ""

    @pytest.mark.integration
    def test_url_after_open(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "url", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.url is not None
        assert "example.com" in resp.data.url

    @pytest.mark.integration
    def test_title_after_open(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "title", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.title is not None
        assert "Example" in resp.data.title

    @pytest.mark.integration
    def test_snapshot(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "snapshot", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.snapshot is not None
        assert "[ref=e" in resp.data.snapshot

    @pytest.mark.integration
    def test_snapshot_interactive(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager,
            {"id": "r2", "action": "snapshot", "params": {"interactive": True}},
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        snapshot = resp.data.snapshot
        assert snapshot is not None
        assert "link" in snapshot

    @pytest.mark.integration
    def test_click_link(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        # Take snapshot to build refs
        _ = execute(
            self.manager,
            {"id": "r2", "action": "snapshot", "params": {"interactive": True}},
        )
        # Find a link ref and click it
        entry = next(e for e in self.manager.refs._entries.values() if e.role == "link")
        resp = execute(
            self.manager,
            {"id": "r3", "action": "click", "params": {"ref": f"@{entry.ref}"}},
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_click_invalid_ref(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager, {"id": "r2", "action": "click", "params": {"ref": "@e999"}}
        )
        assert resp.success is False
        assert "not found" in resp.error.lower()

    @pytest.mark.integration
    def test_eval(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager,
            {"id": "r2", "action": "eval", "params": {"expression": "1 + 1"}},
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result == 2

    @pytest.mark.integration
    def test_eval_document_title(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager,
            {"id": "r2", "action": "eval", "params": {"expression": "document.title"}},
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert isinstance(resp.data.result, str)
        assert "Example" in resp.data.result

    @pytest.mark.integration
    def test_screenshot_base64(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "screenshot", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.base64 is not None
        assert len(resp.data.base64) > 100

    @pytest.mark.integration
    def test_screenshot_to_file(self, tmp_path: Path):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        path = str(tmp_path / "test.png")
        resp = execute(
            self.manager, {"id": "r2", "action": "screenshot", "params": {"path": path}}
        )
        assert resp.success is True
        import os

        assert os.path.exists(path)
        assert os.path.getsize(path) > 100

    @pytest.mark.integration
    def test_scroll(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "scroll",
                "params": {"direction": "down", "amount": 200},
            },
        )
        assert resp.success is True
        # The X axis is a distinct branch in the handler (scrollBy(dx, 0)).
        right = execute(
            self.manager,
            {
                "id": "r3",
                "action": "scroll",
                "params": {"direction": "right", "amount": 200},
            },
        )
        assert right.success is True
        left = execute(
            self.manager,
            {
                "id": "r4",
                "action": "scroll",
                "params": {"direction": "left", "amount": 200},
            },
        )
        assert left.success is True

    @pytest.mark.integration
    def test_wait_ms(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager, {"id": "r2", "action": "wait", "params": {"ms": 100}}
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_back_forward_history(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        _ = execute(
            self.manager,
            {
                "id": "r2",
                "action": "open",
                "params": {
                    "url": "https://www.iana.org/domains/reserved",
                    "headless": True,
                },
            },
        )
        # Go back
        resp = execute(self.manager, {"id": "r3", "action": "back", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.url is not None
        assert "example.com" in resp.data.url
        # Go forward
        resp = execute(self.manager, {"id": "r4", "action": "forward", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.url is not None
        assert "iana.org" in resp.data.url

    @pytest.mark.integration
    def test_back_at_start(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "back", "params": {}})
        assert resp.success is False
        assert "no previous" in resp.error.lower()

    @pytest.mark.integration
    def test_reload(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "reload", "params": {}})
        assert resp.success is True

    @pytest.mark.integration
    def test_tabs(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "tabs", "params": {}})
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        tabs = resp.data.tabs
        assert tabs is not None
        assert len(tabs) >= 1
        assert tabs[0]["active"] is True

    @pytest.mark.integration
    def test_cookies_list(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(
            self.manager, {"id": "r2", "action": "cookies", "params": {"op": "list"}}
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.cookies is not None

    @pytest.mark.integration
    def test_close(self):
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r2", "action": "close", "params": {}})
        assert resp.success is True
        assert self.manager.is_running is False

    @pytest.mark.integration
    def test_reopen_after_close(self):
        """Test that browser can be relaunched after close."""
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        _ = execute(self.manager, {"id": "r2", "action": "close", "params": {}})
        resp = execute(
            self.manager,
            {
                "id": "r3",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_history_resets_after_close(self):
        """After close + reopen, back should fail (history cleared)."""
        _ = execute(
            self.manager,
            {
                "id": "r1",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        _ = execute(self.manager, {"id": "r2", "action": "close", "params": {}})
        _ = execute(
            self.manager,
            {
                "id": "r3",
                "action": "open",
                "params": {"url": "https://example.com", "headless": True},
            },
        )
        resp = execute(self.manager, {"id": "r4", "action": "back", "params": {}})
        assert resp.success is False


class TestFixtureIntegration:
    """Integration tests using local HTML fixture (no network needed)."""

    manager: BrowserManager = BrowserManager()

    @pytest.fixture(autouse=True)
    def setup_browser(self):
        self.manager = BrowserManager()
        _ = execute(
            self.manager,
            {
                "id": "r0",
                "action": "open",
                "params": {"url": FIXTURE_URL, "headless": True},
            },
        )
        yield
        self.manager.close()

    @pytest.mark.integration
    def test_fill(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        # Find the textbox ref
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "textbox"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "fill",
                "params": {"ref": f"@{entry.ref}", "text": "Alice"},
            },
        )
        assert resp.success is True
        # Verify value was set
        resp = execute(
            self.manager,
            {
                "id": "r3",
                "action": "eval",
                "params": {"expression": "document.getElementById('name').value"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result == "Alice"

    @pytest.mark.integration
    def test_type(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "textbox"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "type",
                "params": {"ref": f"@{entry.ref}", "text": "Bob"},
            },
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_select(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "combobox"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "select",
                "params": {"ref": f"@{entry.ref}", "value": "Blue"},
            },
        )
        assert resp.success is True
        resp = execute(
            self.manager,
            {
                "id": "r3",
                "action": "eval",
                "params": {"expression": "document.getElementById('color').value"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result == "blue"

    @pytest.mark.integration
    def test_check_toggle(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "checkbox"
        )
        ref = f"@{entry.ref}"
        # Check
        resp = execute(
            self.manager, {"id": "r2", "action": "check", "params": {"ref": ref}}
        )
        assert resp.success is True
        resp = execute(
            self.manager,
            {
                "id": "r3",
                "action": "eval",
                "params": {"expression": "document.getElementById('agree').checked"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result is True
        # Uncheck
        resp = execute(
            self.manager, {"id": "r4", "action": "check", "params": {"ref": ref}}
        )
        assert resp.success is True
        resp = execute(
            self.manager,
            {
                "id": "r5",
                "action": "eval",
                "params": {"expression": "document.getElementById('agree').checked"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result is False

    @pytest.mark.integration
    def test_hover(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "button"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "hover",
                "params": {"ref": f"@{entry.ref}"},
            },
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_click_button(self):
        """Click a non-link button and verify side effect."""
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "button"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "click",
                "params": {"ref": f"@{entry.ref}"},
            },
        )
        assert resp.success is True
        resp = execute(
            self.manager,
            {
                "id": "r3",
                "action": "eval",
                "params": {
                    "expression": "document.getElementById('output').textContent"
                },
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result == "clicked"

    @pytest.mark.integration
    def test_press(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "textbox"
        )
        # Focus the textbox first
        _ = execute(
            self.manager,
            {"id": "r2", "action": "click", "params": {"ref": f"@{entry.ref}"}},
        )
        resp = execute(
            self.manager, {"id": "r3", "action": "press", "params": {"key": "Tab"}}
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_text_by_ref(self):
        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "heading"
        )
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "text",
                "params": {"target": f"@{entry.ref}"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.text is not None
        assert "Test Page" in resp.data.text

    @pytest.mark.integration
    def test_text_by_selector(self):
        resp = execute(
            self.manager,
            {
                "id": "r1",
                "action": "text",
                "params": {"target": "#output"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.text == "ready"

    @pytest.mark.integration
    def test_cookies_export_import(self, tmp_path: Path):
        cookie_file = str(tmp_path / "cookies.json")
        # Export
        resp = execute(
            self.manager,
            {
                "id": "r1",
                "action": "cookies",
                "params": {"op": "export", "path": cookie_file},
            },
        )
        assert resp.success is True
        assert os.path.exists(cookie_file)
        # Import
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "cookies",
                "params": {"op": "import", "path": cookie_file},
            },
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_snapshot_scoped(self):
        resp = execute(
            self.manager,
            {
                "id": "r1",
                "action": "snapshot",
                "params": {"selector": "form"},
            },
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.snapshot is not None
        assert "textbox" in resp.data.snapshot
        # heading is outside form, should not appear
        assert "Test Page" not in resp.data.snapshot

    @pytest.mark.integration
    def test_wait_selector(self):
        resp = execute(
            self.manager,
            {
                "id": "r1",
                "action": "wait",
                "params": {"selector": "#output"},
            },
        )
        assert resp.success is True

    @pytest.mark.integration
    def test_forward_at_end(self):
        resp = execute(self.manager, {"id": "r1", "action": "forward", "params": {}})
        assert resp.success is False
        assert "no next" in resp.error.lower()

    @pytest.mark.integration
    def test_click_waits_for_delayed_banner_dismissal(self):
        html = (
            "data:text/html,"
            "<div id='banner'>"
            "<button type='button' onclick=\""
            "document.getElementById('banner').dataset.closing='1';"
            "setTimeout(() => document.getElementById('banner').remove(), 400)"
            '">Accept All</button>'
            "</div>"
            "<main><h1>Article</h1></main>"
        )
        open_resp = execute(
            self.manager,
            {"id": "r1", "action": "open", "params": {"url": html, "headless": True}},
        )
        assert isinstance(open_resp, OkResponse)
        assert open_resp.data is not None
        assert open_resp.data.snapshot is not None
        assert "Accept All" in open_resp.data.snapshot

        btn = next(
            e
            for e in self.manager.refs._entries.values()
            if e.role == "button" and e.name == "Accept All"
        )
        click_resp = execute(
            self.manager,
            {"id": "r2", "action": "click", "params": {"ref": f"@{btn.ref}"}},
        )
        assert isinstance(click_resp, OkResponse)
        assert click_resp.data is not None
        assert click_resp.data.snapshot is None
        assert click_resp.data.snapshot_diff is not None
        assert "Accept All" in click_resp.data.snapshot_diff
        assert click_resp.data.snapshot_path is not None
        with open(click_resp.data.snapshot_path, encoding="utf-8") as f:
            full_after = f.read()
        assert "Accept All" not in full_after
        assert "Article" in full_after

    @pytest.mark.integration
    def test_click_navigation_returns_full_snapshot(self):
        import http.server
        import threading
        from typing import override

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = (
                    b"<h1>Page 2</h1><button>Done</button>"
                    if self.path == "/p2"
                    else b'<a href="/p2">Go Page 2</a><p>Start</p>'
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                _ = self.wfile.write(body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                del format, args

        srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            _ = execute(
                self.manager,
                {
                    "id": "r1",
                    "action": "open",
                    "params": {
                        "url": f"http://127.0.0.1:{port}/p1",
                        "headless": True,
                    },
                },
            )
            link = next(
                e for e in self.manager.refs._entries.values() if e.role == "link"
            )
            click_resp = execute(
                self.manager,
                {"id": "r2", "action": "click", "params": {"ref": f"@{link.ref}"}},
            )
            assert isinstance(click_resp, OkResponse)
            assert click_resp.data is not None
            assert click_resp.data.snapshot is not None
            assert click_resp.data.snapshot_diff is None
            assert "Page 2" in click_resp.data.snapshot
        finally:
            srv.shutdown()
            srv.server_close()

    @pytest.mark.integration
    def test_noop_click_returns_unchanged_with_path(self):
        html = "data:text/html,<button type='button'>Noop</button>"
        _ = execute(
            self.manager,
            {"id": "r1", "action": "open", "params": {"url": html, "headless": True}},
        )
        btn = next(e for e in self.manager.refs._entries.values() if e.role == "button")
        # First click moves focus ([active]) onto the button;
        # second click is a true no-op.
        first_click = execute(
            self.manager,
            {"id": "r2", "action": "click", "params": {"ref": f"@{btn.ref}"}},
        )
        assert isinstance(first_click, OkResponse)
        assert first_click.data is not None
        baseline_path = first_click.data.snapshot_path
        assert baseline_path is not None

        second_click = execute(
            self.manager,
            {"id": "r3", "action": "click", "params": {"ref": f"@{btn.ref}"}},
        )
        assert isinstance(second_click, OkResponse)
        assert second_click.data is not None
        assert second_click.data.snapshot is None
        assert second_click.data.snapshot_diff is None
        assert second_click.data.snapshot_unchanged is True
        assert second_click.data.snapshot_path == baseline_path
        assert os.path.exists(baseline_path)

    @pytest.mark.integration
    def test_type_returns_diff_quickly(self):
        import time

        _ = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        entry = next(
            e for e in self.manager.refs._entries.values() if e.role == "textbox"
        )
        t0 = time.monotonic()
        resp = execute(
            self.manager,
            {
                "id": "r2",
                "action": "type",
                "params": {"ref": f"@{entry.ref}", "text": "Bob", "humanize": False},
            },
        )
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.snapshot_diff is not None
        assert "Bob" in resp.data.snapshot_diff

    @pytest.mark.integration
    def test_eval_does_not_return_snapshot(self):
        resp = execute(
            self.manager,
            {"id": "r1", "action": "eval", "params": {"expression": "1 + 1"}},
        )
        assert isinstance(resp, OkResponse)
        assert resp.data is not None
        assert resp.data.result == 2
        assert resp.data.snapshot is None
        assert resp.data.snapshot_diff is None
        assert resp.data.snapshot_unchanged is None
        assert resp.data.snapshot_path is None

    @pytest.mark.integration
    def test_explicit_snapshot_always_returns_full(self):
        first = execute(self.manager, {"id": "r1", "action": "snapshot", "params": {}})
        second = execute(self.manager, {"id": "r2", "action": "snapshot", "params": {}})
        assert isinstance(first, OkResponse) and isinstance(second, OkResponse)
        assert second.data is not None
        assert second.data.snapshot is not None
        assert second.data.snapshot_unchanged is None
        assert second.data.snapshot_diff is None

    @pytest.mark.integration
    def test_close_cleans_up_snapshot_temp_dir(self):
        snap_resp = execute(
            self.manager, {"id": "r1", "action": "snapshot", "params": {}}
        )
        assert isinstance(snap_resp, OkResponse)
        assert snap_resp.data is not None
        snap_path = snap_resp.data.snapshot_path
        assert snap_path is not None
        assert os.path.exists(snap_path)

        close_resp = execute(
            self.manager, {"id": "r2", "action": "close", "params": {}}
        )
        assert close_resp.success is True
        assert not os.path.exists(snap_path)
