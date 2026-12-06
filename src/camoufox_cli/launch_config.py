"""Browser launch configuration, explicit option tracking, and conflict errors."""

from __future__ import annotations

import logging
import os
from typing import ClassVar, NamedTuple, Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

logger = logging.getLogger(__name__)

FLAG_HEADED: str = "--headed"
FLAG_PERSISTENT: str = "--persistent/--user-data-dir"
FLAG_PROXY: str = "--proxy"
FLAG_NO_GEOIP: str = "--no-geoip"
FLAG_LOCALE: str = "--locale"
FLAG_CLONE_FROM: str = "--clone-from"


class LaunchConfigConflictError(ValueError):
    """Raised when an ``open`` command passes conflicting Browser launch flags."""

    def __init__(
        self,
        *,
        browser_id: str,
        shared: bool,
        conflicts: tuple[str, ...],
    ) -> None:
        self.browser_id: str = browser_id
        self.shared: bool = shared
        self.conflicts: tuple[str, ...] = conflicts

        kind = "Shared Browser" if shared else "Browser"
        verb = "conflict" if len(conflicts) > 1 else "conflicts"
        super().__init__(
            f"Launch flag conflict on running {kind} '{browser_id}': "
            + f"{', '.join(conflicts)} {verb} with its active launch configuration."
        )


class BrowserLaunchConfig(BaseModel):
    """Validated and resolved launch options for a single Browser."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    headless: bool = True
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool = True
    locale: str | None = None
    clone_from: str | None = None

    @field_validator("clone_from")
    @classmethod
    def _validate_clone_from_dir(cls, value: str | None) -> str | None:
        """Ensure ``clone_from``, when provided, points to an existing directory."""
        if value is not None and not os.path.isdir(value):
            logger.warning("Clone source profile directory not found: %s", value)
            raise ValueError(f"Clone source profile directory not found: {value}")

        return value

    @model_validator(mode="after")
    def _validate_profile_exclusivity(self) -> Self:
        """Reject combining ``--clone-from`` with ``--persistent/--user-data-dir``."""
        if self.clone_from is not None and self.persistent is not None:
            logger.warning(
                "Rejected launch config combining %s with %s",
                FLAG_CLONE_FROM,
                FLAG_PERSISTENT,
            )
            raise ValueError(f"{FLAG_CLONE_FROM} conflicts with {FLAG_PERSISTENT}")

        return self


class _LaunchOptionCheck(NamedTuple):
    """Comparable launch field pair and its CLI flag name."""

    requested: bool | str | None
    current: bool | str | None
    flag: str


class BrowserLaunchOptions(BaseModel):
    """Explicitly specified Browser launch options from an ``open`` command.

    ``None`` denotes an omitted flag (inherit default when launching a new
    Browser, or skip conflict checking against an already-running Browser).
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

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
