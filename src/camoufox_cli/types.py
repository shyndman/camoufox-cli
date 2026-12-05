"""In-process structural types and shared defaults.

Most types here describe shapes constructed in-process as typed containers
(``TypedDict`` / ``dataclass``). ``Flags`` uses a frozen Pydantic
``BaseModel`` so cross-field CLI option constraints (``--share``/``--session``
and ``--clone-from``/``--persistent``) are validated on the model itself
regardless of flag ordering in ``argv``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar, Self, TypedDict

from pydantic import BaseModel, ConfigDict, model_validator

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


class Flags(BaseModel):
    """Validated and resolved global CLI flags passed from Typer to subcommands.

    Invariants enforced on construction:
        - When ``share`` is set, ``session`` cannot match ``share`` (flat
          Shared Browser / Session namespace).
        - ``clone_from`` and ``persistent`` are mutually exclusive.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    session: str = DEFAULT_SESSION
    share: str | None = None
    runtime_dir: str = DEFAULT_RUNTIME_DIR
    headed: bool = False
    timeout: int = DEFAULT_IDLE_TIMEOUT
    json_output: bool = False
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool = True
    locale: str | None = None
    clone_from: str | None = None

    @model_validator(mode="after")
    def _validate_cross_field_rules(self) -> Self:
        """Reject conflicting Session/Shared Browser names or profile flags."""
        if self.share is not None and self.share == self.session:
            raise ValueError(
                f"--share and --session cannot use the same name '{self.share}'"
            )

        if self.clone_from is not None and self.persistent is not None:
            raise ValueError("--clone-from conflicts with --persistent/--user-data-dir")

        return self

    @classmethod
    def from_cli_options(
        cls,
        *,
        session: str | None,
        share: str | None,
        runtime_dir: str,
        headed: bool,
        timeout: int,
        json_output: bool,
        persistent: bool,
        user_data_dir: str | None,
        proxy: str | None,
        geoip: bool,
        locale: str | None,
        clone_from: str | None,
        resolve_profile_path: Callable[[str], str],
    ) -> Self:
        """Validate raw CLI flags, resolve profile paths, and build ``Flags``.

        Why here instead of Typer option callbacks: Click evaluates option
        callbacks one parameter at a time as flags appear on the command line,
        which makes cross-flag checks depend on flag order unless deferred.
        Evaluating them together here makes validation order-independent.
        """
        if share is not None and session is None:
            raise ValueError("--share requires an explicit --session <id>")

        resolved_session = session if session is not None else DEFAULT_SESSION
        resolved_persistent, clone_src = _resolve_profile_options(
            resolved_session=resolved_session,
            share=share,
            persistent=persistent,
            user_data_dir=user_data_dir,
            clone_from=clone_from,
            resolve_profile_path=resolve_profile_path,
        )

        return cls(
            session=resolved_session,
            share=share,
            runtime_dir=runtime_dir,
            headed=headed,
            timeout=timeout,
            json_output=json_output,
            persistent=resolved_persistent,
            proxy=proxy,
            geoip=geoip,
            locale=locale,
            clone_from=clone_src,
        )


def _resolve_profile_options(
    *,
    resolved_session: str,
    share: str | None,
    persistent: bool,
    user_data_dir: str | None,
    clone_from: str | None,
    resolve_profile_path: Callable[[str], str],
) -> tuple[str | None, str | None]:
    """Resolve ``(persistent, clone_from)`` paths and reject conflicting flags."""
    if clone_from is not None:
        if persistent or user_data_dir is not None:
            raise ValueError("--clone-from conflicts with --persistent/--user-data-dir")

        clone_src = resolve_profile_path(clone_from)
        if not os.path.isdir(clone_src):
            raise ValueError(f"no persistent profile named '{clone_from}'")

        return None, clone_src

    if user_data_dir is not None:
        return user_data_dir, None

    if persistent:
        profile_name = share if share is not None else resolved_session
        return resolve_profile_path(profile_name), None

    return None, None
