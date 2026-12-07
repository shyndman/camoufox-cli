"""Tests for the Typer CLI app, output formatting, and transport safety."""

import importlib.metadata
import json
import logging
import os
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import cast

import pytest
from pydantic import JsonValue, ValidationError
from typer.testing import CliRunner

from camoufox_cli import operations as ops
from camoufox_cli.cli import _format_tabs, app, print_response
from camoufox_cli.operations import (
    ResponseError,
    ensure_daemon,
    get_lock_path,
    get_log_path,
    get_pid_path,
    get_socket_path,
    list_sessions,
    send_command,
    spawn_daemon,
)
from camoufox_cli.protocol import (
    BackCommand,
    CheckCommand,
    ClickCommand,
    CloseCommand,
    CloseTabCommand,
    Command,
    CookiesCommand,
    ErrorResponse,
    EvalCommand,
    FillCommand,
    ForwardCommand,
    HoverCommand,
    OkResponse,
    OpenCommand,
    OpenParams,
    PressCommand,
    ReloadCommand,
    ResponseData,
    ScreenshotCommand,
    ScrollCommand,
    ScrollDirection,
    SelectCommand,
    SessionInfo,
    SnapshotCommand,
    SwitchCommand,
    TabsCommand,
    TextCommand,
    TitleCommand,
    TypeCommand,
    UrlCommand,
    WaitCommand,
    decode_command,
    decode_response,
    encode_command,
    encode_response,
)
from camoufox_cli.types import Flags, Tab

runner = CliRunner()


def _profiles_ab() -> list[str]:
    return ["a", "b"]


def _active_live() -> list[SessionInfo]:
    return [SessionInfo(name="live", browser="live", shared=False)]


def _active_mixed() -> list[SessionInfo]:
    return [
        SessionInfo(name="solo", browser="solo", shared=False),
        SessionInfo(name="w1", browser="team", shared=True),
    ]


def _profiles_empty() -> list[str]:
    return []


@pytest.fixture
def cap(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Intercept the daemon transport so commands are captured, not sent.

    ``box["runtime_dir"]`` is passed to ``ensure_daemon`` and
    ``box["command"]`` is the typed command that ``_run`` would transmit.
    """
    box: dict[str, object] = {}

    def fake_ensure(runtime_dir: str) -> None:
        box["runtime_dir"] = runtime_dir

    def fake_send(_sock_path: str, command: Command) -> OkResponse:
        box["command"] = command
        return OkResponse(id="r1")

    monkeypatch.setattr(ops, "ensure_daemon", fake_ensure)
    monkeypatch.setattr(ops, "send_command", fake_send)
    return box


class TestCli:
    """Drive the Typer app end-to-end (transport monkeypatched via ``cap``)."""

    # --- Navigation ---
    def test_open(self, cap: dict[str, object]):
        result = runner.invoke(app, ["open", "https://example.com"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.url == "https://example.com"

    def test_back(self, cap: dict[str, object]):
        result = runner.invoke(app, ["back"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], BackCommand)

    def test_forward(self, cap: dict[str, object]):
        result = runner.invoke(app, ["forward"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], ForwardCommand)

    def test_reload(self, cap: dict[str, object]):
        result = runner.invoke(app, ["reload"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], ReloadCommand)

    def test_url(self, cap: dict[str, object]):
        result = runner.invoke(app, ["url"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], UrlCommand)

    def test_title(self, cap: dict[str, object]):
        result = runner.invoke(app, ["title"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], TitleCommand)

    def test_close(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        sent: list[tuple[str, Command]] = []

        def fake_send(sock_path: str, command: Command) -> OkResponse:
            sent.append((sock_path, command))
            return OkResponse(id="r1", data=ResponseData(closed=True))

        def fail_ensure(_runtime_dir: str) -> None:
            raise AssertionError("close must not spawn daemon")

        monkeypatch.setattr(ops, "send_command", fake_send)
        monkeypatch.setattr(ops, "ensure_daemon", fail_ensure)

        result = runner.invoke(
            app, ["--runtime-dir", str(tmp_path), "--session", "s1", "close"]
        )
        assert result.exit_code == 0
        assert len(sent) == 1
        assert sent[0][0] == str(tmp_path / "camoufox-cli.sock")
        assert isinstance(sent[0][1], CloseCommand)
        assert sent[0][1].session == "s1"

    def test_close_unreachable_does_not_spawn_daemon(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def fail_ensure(_runtime_dir: str) -> None:
            raise AssertionError("close must not spawn daemon")

        monkeypatch.setattr(ops, "ensure_daemon", fail_ensure)
        result = runner.invoke(app, ["--runtime-dir", str(tmp_path), "--json", "close"])
        assert result.exit_code == 0
        payload = decode_response(result.output)
        assert isinstance(payload, OkResponse)
        assert payload.data is not None
        assert payload.data.closed is True

    def test_close_all_flag_removed(self, cap: dict[str, object]):
        result = runner.invoke(app, ["close", "--all"])
        assert result.exit_code != 0
        assert "command" not in cap

    def test_close_wire_rejects_all_param(self):
        result = decode_command(
            '{"id": "r1", "action": "close", "params": {"all": true}}'
        )
        assert isinstance(result, ErrorResponse)
        assert "all" in result.error

    # --- Snapshot ---
    def test_snapshot_basic(self, cap: dict[str, object]):
        result = runner.invoke(app, ["snapshot"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, SnapshotCommand)
        assert cmd.params.interactive is False

    def test_snapshot_interactive(self, cap: dict[str, object]):
        result = runner.invoke(app, ["snapshot", "-i"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, SnapshotCommand)
        assert cmd.params.interactive is True

    def test_snapshot_scoped(self, cap: dict[str, object]):
        result = runner.invoke(app, ["snapshot", "-s", "#main"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, SnapshotCommand)
        assert cmd.params.selector == "#main"

    # --- Interaction ---
    def test_click(self, cap: dict[str, object]):
        result = runner.invoke(app, ["click", "@e1"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ClickCommand)
        assert cmd.params.ref == "@e1"

    def test_fill(self, cap: dict[str, object]):
        result = runner.invoke(app, ["fill", "@e1", "hello"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, FillCommand)
        assert cmd.params.ref == "@e1"
        assert cmd.params.text == "hello"

    def test_type(self, cap: dict[str, object]):
        result = runner.invoke(app, ["type", "@e1", "hello"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, TypeCommand)
        assert cmd.params.ref == "@e1"
        assert cmd.params.text == "hello"

    def test_select(self, cap: dict[str, object]):
        result = runner.invoke(app, ["select", "@e1", "Option A"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, SelectCommand)
        assert cmd.params.ref == "@e1"
        assert cmd.params.value == "Option A"

    def test_check(self, cap: dict[str, object]):
        result = runner.invoke(app, ["check", "@e1"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, CheckCommand)
        assert cmd.params.ref == "@e1"

    def test_hover(self, cap: dict[str, object]):
        result = runner.invoke(app, ["hover", "@e1"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, HoverCommand)
        assert cmd.params.ref == "@e1"

    def test_press(self, cap: dict[str, object]):
        result = runner.invoke(app, ["press", "Enter"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, PressCommand)
        assert cmd.params.key == "Enter"

    # --- Data extraction ---
    def test_text(self, cap: dict[str, object]):
        result = runner.invoke(app, ["text", "@e1"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, TextCommand)
        assert cmd.params.target == "@e1"

    def test_eval(self, cap: dict[str, object]):
        result = runner.invoke(app, ["eval", "document.title"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, EvalCommand)
        assert cmd.params.expression == "document.title"

    def test_screenshot(self, cap: dict[str, object]):
        result = runner.invoke(app, ["screenshot", "out.png"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScreenshotCommand)
        assert cmd.params.path == "out.png"

    def test_screenshot_full(self, cap: dict[str, object]):
        result = runner.invoke(app, ["screenshot", "--full", "out.png"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScreenshotCommand)
        assert cmd.params.full_page is True
        assert cmd.params.path == "out.png"

    def test_screenshot_no_args(self, cap: dict[str, object]):
        result = runner.invoke(app, ["screenshot"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScreenshotCommand)
        assert cmd.params.path is None

    # --- Scroll & Wait ---
    def test_scroll_down(self, cap: dict[str, object]):
        result = runner.invoke(app, ["scroll", "down"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScrollCommand)
        assert cmd.params.direction == ScrollDirection.down
        assert cmd.params.amount == 500

    def test_scroll_up_custom(self, cap: dict[str, object]):
        result = runner.invoke(app, ["scroll", "up", "300"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScrollCommand)
        assert cmd.params.direction == ScrollDirection.up
        assert cmd.params.amount == 300

    def test_scroll_left(self, cap: dict[str, object]):
        result = runner.invoke(app, ["scroll", "left"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScrollCommand)
        assert cmd.params.direction == ScrollDirection.left

    def test_scroll_right(self, cap: dict[str, object]):
        result = runner.invoke(app, ["scroll", "right", "800"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, ScrollCommand)
        assert cmd.params.direction == ScrollDirection.right
        assert cmd.params.amount == 800

    def test_wait_ms(self, cap: dict[str, object]):
        result = runner.invoke(app, ["wait", "2000"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, WaitCommand)
        assert cmd.params.ms == 2000

    def test_wait_ref(self, cap: dict[str, object]):
        result = runner.invoke(app, ["wait", "@e1"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, WaitCommand)
        assert cmd.params.ref == "@e1"

    def test_wait_selector(self, cap: dict[str, object]):
        result = runner.invoke(app, ["wait", "#loading"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, WaitCommand)
        assert cmd.params.selector == "#loading"

    def test_wait_url(self, cap: dict[str, object]):
        result = runner.invoke(app, ["wait", "--url", "*/dashboard"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, WaitCommand)
        assert cmd.params.url == "*/dashboard"

    # --- Tabs ---
    def test_tabs(self, cap: dict[str, object]):
        result = runner.invoke(app, ["tabs"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], TabsCommand)

    def test_switch(self, cap: dict[str, object]):
        result = runner.invoke(app, ["switch", "2"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, SwitchCommand)
        assert cmd.params.index == 2

    def test_close_tab(self, cap: dict[str, object]):
        result = runner.invoke(app, ["close-tab"])
        assert result.exit_code == 0
        assert isinstance(cap["command"], CloseTabCommand)

    # --- Cookies sub-app ---
    def test_cookies_list(self, cap: dict[str, object]):
        result = runner.invoke(app, ["cookies", "list"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, CookiesCommand)
        assert cmd.params.op == "list"

    def test_cookies_export(self, cap: dict[str, object]):
        result = runner.invoke(app, ["cookies", "export", "c.json"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, CookiesCommand)
        assert cmd.params.op == "export"
        assert cmd.params.path == "c.json"

    def test_cookies_import(self, cap: dict[str, object]):
        result = runner.invoke(app, ["cookies", "import", "c.json"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, CookiesCommand)
        assert cmd.params.op == "import"
        assert cmd.params.path == "c.json"

    # --- Error cases ---
    def test_unknown_command(self, cap: dict[str, object]):
        assert runner.invoke(app, ["nonexistent"]).exit_code != 0
        assert "command" not in cap

    def test_open_missing_url(self, cap: dict[str, object]):
        assert runner.invoke(app, ["open"]).exit_code != 0
        assert "command" not in cap

    def test_fill_missing_text(self, cap: dict[str, object]):
        assert runner.invoke(app, ["fill", "@e1"]).exit_code != 0
        assert "command" not in cap

    def test_scroll_non_integer(self, cap: dict[str, object]):
        assert runner.invoke(app, ["scroll", "down", "fast"]).exit_code != 0
        assert "command" not in cap

    def test_scroll_below_minimum(self, cap: dict[str, object]):
        assert runner.invoke(app, ["scroll", "down", "0"]).exit_code != 0
        assert "command" not in cap

    def test_scroll_bad_direction(self, cap: dict[str, object]):
        assert runner.invoke(app, ["scroll", "sideways", "100"]).exit_code != 0
        assert "command" not in cap

    def test_wait_ms_non_integer(self, cap: dict[str, object]):
        # Leading digit routes to ms parsing; trailing garbage must be rejected.
        assert runner.invoke(app, ["wait", "2000ms"]).exit_code != 0
        assert "command" not in cap

    def test_switch_non_integer(self, cap: dict[str, object]):
        assert runner.invoke(app, ["switch", "last"]).exit_code != 0
        assert "command" not in cap

    def test_timeout_non_integer(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--timeout", "soon", "open", "https://x"])
        assert result.exit_code != 0
        assert "command" not in cap

    def test_timeout_below_minimum(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--timeout", "0", "open", "https://x"])
        assert result.exit_code != 0
        assert "command" not in cap

    @pytest.mark.parametrize(
        ("argv", "expected_field"),
        [
            (["open", ""], "url"),
            (["click", ""], "ref"),
            (["wait", "--url", ""], "url"),
            (["wait", ""], "selector"),
            (["cookies", "export", ""], "path"),
            (["cookies", "import", ""], "path"),
        ],
    )
    def test_empty_required_args_exit_cleanly_without_traceback(
        self,
        cap: dict[str, object],
        caplog: pytest.LogCaptureFixture,
        argv: list[str],
        expected_field: str,
    ):
        with caplog.at_level(logging.WARNING, logger="camoufox_cli.cli"):
            result = runner.invoke(app, argv)

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert result.output.startswith("Error: ")
        assert expected_field in result.output
        assert "ValidationError" not in result.output
        assert "Traceback" not in result.output
        assert "Rejected invalid CLI arguments" in caplog.text
        assert "command" not in cap

    # --- Flag resolution ---
    def test_persistent_bare_resolves_default_path(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--persistent", "open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.persistent == os.path.expanduser(
            "~/.camoufox-cli/profiles/default"
        )

    def test_user_data_dir_explicit_path(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--user-data-dir", "/tmp/p", "open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.persistent == "/tmp/p"

    def test_no_persistence_is_none(self, cap: dict[str, object]):
        result = runner.invoke(app, ["open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.persistent is None

    def test_no_geoip(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--no-geoip", "open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.geoip is False

    def test_omitted_launch_flags_stay_none_on_wire_and_exclude_none_omits_them(
        self, cap: dict[str, object]
    ):
        result = runner.invoke(app, ["open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.headless is None
        assert cmd.params.persistent is None
        assert cmd.params.proxy is None
        assert cmd.params.geoip is None
        assert cmd.params.locale is None
        assert cmd.params.clone_from is None

        wire = cast(
            "dict[str, JsonValue]",
            json.loads(encode_command(cmd)),
        )
        assert wire["params"] == {"url": "https://x", "timeout": 1800.0}

    def test_explicit_launch_flags_appear_on_wire(
        self, cap: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ops, "PROFILES_DIR", str(tmp_path))
        (tmp_path / "seed").mkdir()
        result = runner.invoke(
            app,
            [
                "--headed",
                "--proxy",
                "http://127.0.0.1:8080",
                "--no-geoip",
                "--locale",
                "de-DE",
                "--clone-from",
                "seed",
                "open",
                "https://x",
            ],
        )
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        wire = cast(
            "dict[str, JsonValue]",
            json.loads(encode_command(cmd)),
        )
        assert wire["params"] == {
            "url": "https://x",
            "headless": False,
            "timeout": 1800.0,
            "proxy": "http://127.0.0.1:8080",
            "geoip": False,
            "locale": "de-DE",
            "clone_from": str(tmp_path / "seed"),
        }

    def test_open_carries_all_launch_options(self, cap: dict[str, object]):
        result = runner.invoke(
            app,
            [
                "--session",
                "s1",
                "--runtime-dir",
                "/tmp/rt",
                "--headed",
                "--timeout",
                "45",
                "--proxy",
                "http://127.0.0.1:8080",
                "--no-geoip",
                "--locale",
                "en-GB",
                "open",
                "https://x",
            ],
        )
        assert result.exit_code == 0
        assert cap["runtime_dir"] == "/tmp/rt"
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.session == "s1"
        assert cmd.params.headless is False
        assert cmd.params.timeout == 45
        assert cmd.params.proxy == "http://127.0.0.1:8080"
        assert cmd.params.geoip is False
        assert cmd.params.locale == "en-GB"

    def test_session_flag_forwarded_on_non_open(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--session", "s1", "url"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, UrlCommand)
        assert cmd.session == "s1"
        assert cmd.share is None

    # --- --share flag validation & resolution ---
    def test_share_requires_explicit_session(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--share", "pool", "open", "https://x"])
        assert result.exit_code == 1
        assert "requires an explicit --session" in result.output
        assert "command" not in cap

    def test_share_rejects_same_name_as_session(self, cap: dict[str, object]):
        result = runner.invoke(
            app, ["--share", "pool", "--session", "pool", "open", "https://x"]
        )
        assert result.exit_code == 1
        assert "same name" in result.output
        assert "command" not in cap

    def test_plain_open_defaults_session_to_default_with_no_share(
        self, cap: dict[str, object]
    ):
        result = runner.invoke(app, ["open", "https://x"])
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.session == "default"
        assert cmd.share is None

    def test_share_with_session_forwarded_on_open_and_non_open(
        self, cap: dict[str, object], tmp_path: Path
    ):
        result = runner.invoke(
            app, ["--share", "team", "--session", "w1", "open", "https://x"]
        )
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.session == "w1"
        assert cmd.share == "team"

        res_url = runner.invoke(app, ["--share", "team", "--session", "w1", "url"])
        assert res_url.exit_code == 0
        url_cmd = cap["command"]
        assert isinstance(url_cmd, UrlCommand)
        assert url_cmd.session == "w1"
        assert url_cmd.share == "team"

        res_close = runner.invoke(
            app,
            [
                "--runtime-dir",
                str(tmp_path),
                "--share",
                "team",
                "--session",
                "w1",
                "close",
            ],
        )
        assert res_close.exit_code == 0
        close_cmd = cap["command"]
        assert isinstance(close_cmd, CloseCommand)
        assert close_cmd.session == "w1"
        assert close_cmd.share == "team"

    def test_share_persistent_resolves_to_shared_browser_name(
        self, cap: dict[str, object]
    ):
        result = runner.invoke(
            app,
            ["--share", "team", "--session", "w1", "--persistent", "open", "https://x"],
        )
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.persistent == os.path.expanduser(
            "~/.camoufox-cli/profiles/team"
        )

    def test_share_user_data_dir_overrides_persistent(self, cap: dict[str, object]):
        result = runner.invoke(
            app,
            [
                "--share",
                "team",
                "--session",
                "w1",
                "--user-data-dir",
                "/tmp/custom-shared",
                "open",
                "https://x",
            ],
        )
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.params.persistent == "/tmp/custom-shared"

    # --- Flag ordering: global options must precede the subcommand ---
    def test_option_after_subcommand_rejected(self, cap: dict[str, object]):
        result = runner.invoke(app, ["open", "https://x", "--session", "s1"])
        assert result.exit_code != 0
        assert "command" not in cap

    # --- sessions listing ---
    def test_sessions_persistent_lists_profiles(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(ops, "list_persistent_sessions", _profiles_ab)
        monkeypatch.setattr(ops, "list_sessions", lambda _rd="/tmp": _active_live())
        result = runner.invoke(app, ["sessions", "--persistent"])
        assert result.exit_code == 0
        assert f"From {ops.PROFILES_DIR}/:" in result.output
        assert result.output.split() == ["From", f"{ops.PROFILES_DIR}/:", "a", "b"]

    def test_sessions_active_by_default(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(ops, "list_persistent_sessions", _profiles_ab)
        monkeypatch.setattr(ops, "list_sessions", lambda _rd="/tmp": _active_live())
        result = runner.invoke(app, ["sessions"])
        assert result.exit_code == 0
        assert result.output.split() == ["live"]

    def test_sessions_annotates_tenant_sessions_human_and_json(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ops, "list_sessions", lambda _rd="/tmp": _active_mixed())

        human = runner.invoke(app, ["sessions"])
        assert human.exit_code == 0
        assert human.output.splitlines() == ["solo", "w1 (browser: team)"]

        as_json = runner.invoke(app, ["--json", "sessions"])
        assert as_json.exit_code == 0
        assert json.loads(as_json.output) == [
            {"name": "solo", "browser": "solo", "shared": False},
            {"name": "w1", "browser": "team", "shared": True},
        ]

    def test_sessions_without_daemon_prints_none_and_never_spawns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        def fail_spawn(_rd: str) -> None:
            raise AssertionError("sessions must not spawn daemon")

        monkeypatch.setattr(ops, "spawn_daemon", fail_spawn)
        result = runner.invoke(app, ["--runtime-dir", str(tmp_path), "sessions"])
        assert result.exit_code == 0
        assert result.output.strip() == "No active sessions."

        result_json = runner.invoke(
            app, ["--runtime-dir", str(tmp_path), "--json", "sessions"]
        )
        assert result_json.exit_code == 0
        assert json.loads(result_json.output) == []

    def test_sessions_persistent_empty_message(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(ops, "list_persistent_sessions", _profiles_empty)
        result = runner.invoke(app, ["sessions", "--persistent"])
        assert result.exit_code == 0
        assert "No persistent profiles." in result.output

    def test_clone_from_passes_source_path(
        self, cap: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ops, "PROFILES_DIR", str(tmp_path))
        (tmp_path / "src").mkdir()
        result = runner.invoke(
            app,
            ["--session", "work", "--clone-from", "src", "open", "https://x"],
        )
        assert result.exit_code == 0
        cmd = cap["command"]
        assert isinstance(cmd, OpenCommand)
        assert cmd.session == "work"
        assert cmd.params.clone_from == str(tmp_path / "src")
        assert cmd.params.persistent is None

    def test_clone_from_missing_source_errors(
        self, cap: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ops, "PROFILES_DIR", str(tmp_path))
        result = runner.invoke(app, ["--clone-from", "nope", "open", "https://x"])
        assert result.exit_code == 1
        assert "command" not in cap

    def test_clone_from_conflicts_with_persistent(
        self, cap: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ops, "PROFILES_DIR", str(tmp_path))
        (tmp_path / "src").mkdir()
        result = runner.invoke(
            app,
            ["--clone-from", "src", "--persistent", "open", "https://x"],
        )
        assert result.exit_code == 1
        assert "command" not in cap

    # --- Version ---
    def test_version_prints_package_version(self, cap: dict[str, object]):
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert result.output.strip() == f"v{importlib.metadata.version('camoufox-cli')}"
        assert "command" not in cap
        assert "runtime_dir" not in cap


class TestRuntimePaths:
    def test_default_runtime_dir_paths(self):
        assert get_socket_path() == "/tmp/camoufox-cli.sock"
        assert get_pid_path() == "/tmp/camoufox-cli.pid"
        assert get_lock_path() == "/tmp/camoufox-cli.lock"
        assert get_log_path() == "/tmp/camoufox-cli.log"

    def test_custom_runtime_dir_paths(self):
        assert get_socket_path("/tmp/rt") == "/tmp/rt/camoufox-cli.sock"
        assert get_pid_path("/tmp/rt") == "/tmp/rt/camoufox-cli.pid"
        assert get_lock_path("/tmp/rt") == "/tmp/rt/camoufox-cli.lock"
        assert get_log_path("/tmp/rt") == "/tmp/rt/camoufox-cli.log"


class TestCliSocketSafety:
    def test_ensure_daemon_never_unlinks_stale_socket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        sock_path = Path(get_socket_path(str(tmp_path)))
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.close()  # stale bound socket with nobody listening

        spawn_calls: list[str] = []
        monkeypatch.setattr(ops, "spawn_daemon", spawn_calls.append)

        ensure_daemon(str(tmp_path))

        assert spawn_calls == [str(tmp_path)]
        assert sock_path.exists()

    def test_list_sessions_with_stale_socket_never_unlinks_and_returns_empty(
        self, tmp_path: Path
    ):
        sock_path = Path(get_socket_path(str(tmp_path)))
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.close()

        assert list_sessions(str(tmp_path)) == []
        assert sock_path.exists()

    def test_spawn_daemon_polls_connect_past_stale_socket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        sock_path = Path(get_socket_path(str(tmp_path)))
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stale.bind(str(sock_path))
        stale.close()

        srv_holder: list[socket.socket] = []

        class _FakePopen:
            pid: int = 12345

            def __init__(self, *_args: object, **_kwargs: object) -> None:
                def _bind_later() -> None:
                    time.sleep(0.08)
                    sock_path.unlink(missing_ok=True)
                    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    srv_holder.append(srv)

                threading.Thread(target=_bind_later, daemon=True).start()

            def poll(self) -> int | None:
                return None

        monkeypatch.setattr(subprocess, "Popen", _FakePopen)
        monkeypatch.setattr(ops, "DAEMON_POLL_INTERVAL_S", 0.02)

        try:
            spawn_daemon(str(tmp_path))
            assert sock_path.exists()
        finally:
            for srv in srv_holder:
                srv.close()

    def test_spawn_daemon_respawns_when_child_loses_lock_to_exiting_daemon(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        sock_path = Path(get_socket_path(str(tmp_path)))
        srv_holder: list[socket.socket] = []
        spawns = 0

        class _FlakyPopen:
            pid: int

            def __init__(self, *_args: object, **_kwargs: object) -> None:
                nonlocal spawns
                spawns += 1
                self.pid = 2000 + spawns
                self._attempt: int = spawns
                if self._attempt == 2:
                    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    srv.bind(str(sock_path))
                    srv.listen(4)
                    srv_holder.append(srv)

            def poll(self) -> int | None:
                return 0 if self._attempt == 1 else None

        monkeypatch.setattr(subprocess, "Popen", _FlakyPopen)
        monkeypatch.setattr(ops, "DAEMON_POLL_INTERVAL_S", 0.02)

        try:
            spawn_daemon(str(tmp_path))
            assert spawns == 2
            assert sock_path.exists()
        finally:
            for srv in srv_holder:
                srv.close()


class TestListPersistentSessions:
    def test_lists_only_directories_sorted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        (tmp_path / "beta").mkdir()
        (tmp_path / "alpha").mkdir()
        _ = (tmp_path / "stray.txt").write_text("x")
        monkeypatch.setattr(ops, "PROFILES_DIR", str(tmp_path))
        assert ops.list_persistent_sessions() == ["alpha", "beta"]

    def test_missing_dir_returns_empty(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(ops, "PROFILES_DIR", "/nonexistent/xyz")
        assert ops.list_persistent_sessions() == []


class TestFormatTabs:
    def test_active_tab_is_marked(self):
        tabs: list[Tab] = [
            {"index": 0, "url": "https://a", "title": "A", "active": False},
            {"index": 1, "url": "https://b", "title": "B", "active": True},
        ]
        lines = _format_tabs(tabs).splitlines()
        assert lines[0][0] == " "
        assert lines[1].startswith("* 1")
        assert "0" in lines[0]
        assert "https://b" in lines[1]

    def test_empty_tab_list(self):
        assert _format_tabs([]) == "(no tabs)"

    def test_titles_are_column_aligned(self):
        tabs: list[Tab] = [
            {"index": 0, "url": "https://a", "title": "short", "active": True},
            {
                "index": 1,
                "url": "https://b",
                "title": "a much longer title",
                "active": False,
            },
        ]
        lines = _format_tabs(tabs).splitlines()
        assert lines[0].index("https://a") == lines[1].index("https://b")


class TestPrintResponseTabs:
    def test_renders_table_for_tabs_only_response(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                tabs=[{"index": 0, "url": "https://a", "title": "A", "active": True}]
            ),
        )
        print_response(resp, json_mode=False)
        out = capsys.readouterr().out
        assert "* 0" in out
        assert "{" not in out  # not a raw JSON dump

    def test_appends_table_after_primary_output(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                text="hello",
                tabs=[{"index": 0, "url": "https://a", "title": "A", "active": True}],
            ),
        )
        print_response(resp, json_mode=False)
        lines = capsys.readouterr().out.splitlines()
        assert lines[0] == "hello"
        assert lines[1].startswith("* 0")


class TestPrintResponseSnapshot:
    def test_full_snapshot_prints_tree_and_path(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                snapshot='- heading "Hi" [ref=e1]',
                snapshot_path="/tmp/snap-0001.yml",
            ),
        )
        print_response(resp, json_mode=False)
        out = capsys.readouterr().out.splitlines()
        assert out == ['- heading "Hi" [ref=e1]', "[snapshot: /tmp/snap-0001.yml]"]

    def test_snapshot_diff_prints_diff_and_path(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                snapshot_diff='@@ -1,2 +1,1 @@\n-- button "Banner" [ref=e2]',
                snapshot_path="/tmp/snap-0002.yml",
            ),
        )
        print_response(resp, json_mode=False)
        out = capsys.readouterr().out
        assert '-- button "Banner" [ref=e2]' in out
        assert "[snapshot: /tmp/snap-0002.yml]" in out

    def test_snapshot_unchanged_prints_marker_and_path(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                snapshot_unchanged=True,
                snapshot_path="/tmp/snap-0001.yml",
            ),
        )
        print_response(resp, json_mode=False)
        out = capsys.readouterr().out.strip()
        assert out == "(no change) [snapshot: /tmp/snap-0001.yml]"

    def test_open_response_prints_title_url_snapshot_and_path(
        self, capsys: pytest.CaptureFixture[str]
    ):
        resp = OkResponse(
            id="r1",
            data=ResponseData(
                title="Example",
                url="https://example.com",
                snapshot='- heading "Example" [ref=e1]',
                snapshot_path="/tmp/snap-0001.yml",
            ),
        )
        print_response(resp, json_mode=False)
        out = capsys.readouterr().out.splitlines()
        assert out == [
            "Example",
            "https://example.com",
            '- heading "Example" [ref=e1]',
            "[snapshot: /tmp/snap-0001.yml]",
        ]


class TestPrintResponseTypedFields:
    def test_prints_text_including_empty(self, capsys: pytest.CaptureFixture[str]):
        print_response(OkResponse(id="r1", data=ResponseData(text="hello")), False)
        assert capsys.readouterr().out == "hello\n"

        print_response(OkResponse(id="r1", data=ResponseData(text="")), False)
        assert capsys.readouterr().out == "\n"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (None, "null\n"),
            (0, "0\n"),
            (False, "false\n"),
            ({"a": 1}, '{"a": 1}\n'),
            ("plain", "plain\n"),
        ],
    )
    def test_prints_eval_results(
        self,
        capsys: pytest.CaptureFixture[str],
        value: JsonValue,
        expected: str,
    ):
        print_response(OkResponse(id="r1", data=ResponseData(result=value)), False)
        assert capsys.readouterr().out == expected

    def test_prints_null_eval_result_after_wire_round_trip(
        self, capsys: pytest.CaptureFixture[str]
    ):
        wire = encode_response(OkResponse(id="r1", data=ResponseData(result=None)))
        decoded = decode_response(wire)

        print_response(decoded, json_mode=False)
        assert capsys.readouterr().out == "null\n"

        print_response(decoded, json_mode=True)
        assert json.loads(capsys.readouterr().out) == {
            "id": "r1",
            "success": True,
            "data": {"result": None},
        }

        bare_wire = encode_response(OkResponse(id="r2"))
        print_response(decode_response(bare_wire), json_mode=True)
        assert json.loads(capsys.readouterr().out) == {"id": "r2", "success": True}

    def test_closed_is_silent(self, capsys: pytest.CaptureFixture[str]):
        print_response(OkResponse(id="r1", data=ResponseData(closed=True)), False)
        assert capsys.readouterr().out == ""

    def test_title_only_and_json_fallback(self, capsys: pytest.CaptureFixture[str]):
        print_response(
            OkResponse(id="r1", data=ResponseData(title="Only Title")), False
        )
        assert capsys.readouterr().out == "Only Title\n"

        print_response(
            OkResponse(id="r1", data=ResponseData(path="/tmp/out.png", count=2)),
            False,
        )
        assert json.loads(capsys.readouterr().out) == {
            "path": "/tmp/out.png",
            "count": 2,
        }


class TestSendCommandRetrySafety:
    """Regression for issue #3: a reply failure after the command is delivered
    must surface as ResponseError so the caller never re-runs the action."""

    def _serve_once(
        self, sock_path: str, counter: list[int], reply: bytes
    ) -> threading.Thread:
        def run() -> None:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)
            srv.settimeout(5)
            conn: socket.socket
            # socket.accept() peer address is Any in typeshed; discarded _ stays Any.
            conn, _ = srv.accept()  # pyright: ignore[reportAny]
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            counter[0] += 1  # the (non-idempotent) action runs here
            conn.sendall(reply)
            conn.close()
            srv.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_truncated_reply_raises_response_error_without_re_execution(self):
        d = tempfile.mkdtemp()
        sock_path = os.path.join(d, "d.sock")
        counter = [0]
        # Daemon dies mid-response: truncated JSON the client cannot parse.
        t = self._serve_once(sock_path, counter, b'{"id":"r1","succ')
        time.sleep(0.1)

        with pytest.raises(ResponseError):
            _ = send_command(sock_path, TitleCommand(id="r1"))

        t.join(timeout=5)
        assert counter[0] == 1  # executed exactly once; no internal retry

    def test_successful_reply_returns_parsed_response(self):
        d = tempfile.mkdtemp()
        sock_path = os.path.join(d, "d.sock")
        counter = [0]
        reply = json.dumps({"id": "r1", "success": True, "data": {}}).encode()
        t = self._serve_once(sock_path, counter, reply)
        time.sleep(0.1)

        resp = send_command(sock_path, TitleCommand(id="r1"))

        t.join(timeout=5)
        assert resp.success is True
        assert counter[0] == 1

    def test_connect_failure_is_not_response_error(self):
        # A daemon that is not yet up must remain retryable (not ResponseError).
        missing = os.path.join(tempfile.mkdtemp(), "nope.sock")
        with pytest.raises(Exception) as exc:
            _ = send_command(missing, TitleCommand(id="r1"))
        assert not isinstance(exc.value, ResponseError)

    def test_send_command_omits_unset_launch_flags_over_socket(self, tmp_path: Path):
        sock_path = str(tmp_path / "wire.sock")
        received: list[bytes] = []

        def run() -> None:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(1)
            srv.settimeout(5)
            conn: socket.socket
            conn, _ = srv.accept()  # pyright: ignore[reportAny]
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            received.append(data)
            conn.sendall(b'{"id":"r1","success":true}\n')
            conn.close()
            srv.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        time.sleep(0.05)

        resp = send_command(
            sock_path,
            OpenCommand(id="r1", params=OpenParams(url="https://example.com")),
        )
        t.join(timeout=5)
        assert resp.success is True
        wire = cast(
            "dict[str, JsonValue]",
            json.loads(received[0].decode("utf-8").strip()),
        )
        assert "share" not in wire
        assert wire["params"] == {"url": "https://example.com", "timeout": 1800.0}


class TestFlagsValidation:
    def test_flags_model_rejects_same_share_and_session(self):
        with pytest.raises(ValidationError, match="same name"):
            _ = Flags(session="pool", share="pool")

    def test_flags_model_rejects_clone_from_with_persistent(self):
        with pytest.raises(ValidationError, match="conflicts"):
            _ = Flags(persistent="/tmp/prof", clone_from="/tmp/src")

    def test_from_cli_options_validates_and_resolves_profiles(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        flags = Flags.from_cli_options(
            session="work",
            share=None,
            runtime_dir="/tmp",
            headed=False,
            timeout=60,
            json_output=True,
            persistent=False,
            user_data_dir=None,
            proxy=None,
            geoip=True,
            locale=None,
            clone_from="src",
            resolve_profile_path=lambda name: str(tmp_path / name),
        )
        assert flags.json_output is True
        assert flags.clone_from == str(tmp_path / "src")
        assert flags.persistent is None
