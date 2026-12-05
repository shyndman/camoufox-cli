"""In-process structural types and shared defaults.

These describe shapes we *construct* in-process and never parse from an
untrusted source, so a TypedDict / dataclass is enough — no validation needed.
Anything that crosses a trust boundary (socket, disk, external lib) lives in
``models.py`` as a Pydantic model instead.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TypedDict

DEFAULT_SESSION: str = "default"
DEFAULT_IDLE_TIMEOUT: int = 1800
DEFAULT_RUNTIME_DIR: str = "/tmp"
DAEMON_BASENAME: str = "camoufox-cli"


@dataclass(frozen=True)
class RuntimePaths:
    """Resolved filesystem paths for the single daemon."""

    runtime_dir: str
    socket_path: str
    pid_path: str
    lock_path: str
    log_path: str


def resolve_runtime_paths(runtime_dir: str = DEFAULT_RUNTIME_DIR) -> RuntimePaths:
    """Build daemon socket, pid, lock, and log paths inside ``runtime_dir``."""
    base = os.path.join(runtime_dir, DAEMON_BASENAME)
    return RuntimePaths(
        runtime_dir=runtime_dir,
        socket_path=f"{base}.sock",
        pid_path=f"{base}.pid",
        lock_path=f"{base}.lock",
        log_path=f"{base}.log",
    )


@dataclass(frozen=True)
class BrowserLaunchConfig:
    """Launch options for a single Browser."""

    headless: bool = True
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool = True
    locale: str | None = None
    clone_from: str | None = None


class Tab(TypedDict):
    """One open browser Tab, as surfaced by ``Session.get_tabs``."""

    index: int
    url: str
    title: str
    active: bool


class _ProxyBase(TypedDict):
    server: str


class ProxySettings(_ProxyBase, total=False):
    """Playwright/Camoufox proxy kwarg. ``server`` always present; credentials
    only when the proxy URL carried them."""

    username: str
    password: str


@dataclass
class Flags:
    """Parsed CLI flags (the non-command half of ``parse_args``).

    Config we build ourselves from argv — a dataclass, not wire data.
    """

    session: str = DEFAULT_SESSION
    share: str | None = None
    runtime_dir: str = DEFAULT_RUNTIME_DIR
    headed: bool = False
    timeout: int = DEFAULT_IDLE_TIMEOUT
    json: bool = False
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool = True
    locale: str | None = None
    clone_from: str | None = None
