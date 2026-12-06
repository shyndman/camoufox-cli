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
from typing import ClassVar, NamedTuple, Self, TypedDict

from pydantic import BaseModel, ConfigDict, model_validator

DEFAULT_SESSION: str = "default"
DEFAULT_IDLE_TIMEOUT: int = 1800
DEFAULT_RUNTIME_DIR: str = "/tmp"
DAEMON_BASENAME: str = "camoufox-cli"

FLAG_HEADED: str = "--headed"
FLAG_PERSISTENT: str = "--persistent/--user-data-dir"
FLAG_PROXY: str = "--proxy"
FLAG_NO_GEOIP: str = "--no-geoip"
FLAG_LOCALE: str = "--locale"
FLAG_CLONE_FROM: str = "--clone-from"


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
    """Resolved launch options for a single Browser."""

    headless: bool = True
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool = True
    locale: str | None = None
    clone_from: str | None = None


class _LaunchOptionCheck(NamedTuple):
    """Comparable launch field pair and its CLI flag name."""

    requested: bool | str | None
    current: bool | str | None
    flag: str


@dataclass(frozen=True)
class BrowserLaunchOptions:
    """Explicitly specified Browser launch options from an ``open`` command.

    ``None`` denotes an omitted flag (inherit default when launching a new
    Browser, or skip conflict checking against an already-running Browser).
    """

    headless: bool | None = None
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool | None = None
    locale: str | None = None
    clone_from: str | None = None

    @property
    def has_explicit_values(self) -> bool:
        """Return True if at least one Browser launch option was specified."""
        return any(
            value is not None
            for value in (
                self.headless,
                self.persistent,
                self.proxy,
                self.geoip,
                self.locale,
                self.clone_from,
            )
        )

    def resolve(self, defaults: BrowserLaunchConfig) -> BrowserLaunchConfig:
        """Fill omitted options from ``defaults`` to produce a concrete config."""
        return BrowserLaunchConfig(
            headless=self.headless if self.headless is not None else defaults.headless,
            persistent=(
                self.persistent if self.persistent is not None else defaults.persistent
            ),
            proxy=self.proxy if self.proxy is not None else defaults.proxy,
            geoip=self.geoip if self.geoip is not None else defaults.geoip,
            locale=self.locale if self.locale is not None else defaults.locale,
            clone_from=(
                self.clone_from if self.clone_from is not None else defaults.clone_from
            ),
        )

    def conflicts_with(self, active: BrowserLaunchConfig) -> list[str]:
        """Return CLI flag names for explicit options that disagree with ``active``."""
        checks: tuple[_LaunchOptionCheck, ...] = (
            _LaunchOptionCheck(self.headless, active.headless, FLAG_HEADED),
            _LaunchOptionCheck(self.persistent, active.persistent, FLAG_PERSISTENT),
            _LaunchOptionCheck(self.proxy, active.proxy, FLAG_PROXY),
            _LaunchOptionCheck(self.geoip, active.geoip, FLAG_NO_GEOIP),
            _LaunchOptionCheck(self.locale, active.locale, FLAG_LOCALE),
            _LaunchOptionCheck(self.clone_from, active.clone_from, FLAG_CLONE_FROM),
        )
        return [
            check.flag
            for check in checks
            if check.requested is not None and check.requested != check.current
        ]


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
