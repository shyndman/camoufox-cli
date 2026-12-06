"""Browser launch configuration, explicit option tracking, and conflict errors."""

from __future__ import annotations

import logging
import os
from typing import ClassVar, NamedTuple, Self, TypedDict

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


class _LaunchConfigFields(TypedDict, total=False):
    """Optional wire fields passed to ``BrowserLaunchConfig.model_validate``."""

    headless: bool
    persistent: str
    proxy: str
    geoip: bool
    locale: str
    clone_from: str


class _LaunchOptionCheck(NamedTuple):
    """Comparable launch field entry and its CLI flag name."""

    field: str
    requested: bool | str | None
    current: bool | str | None
    flag: str


class BrowserLaunchConfig(BaseModel):
    """Validated launch configuration for a Browser.

    Tracks explicitly provided fields via Pydantic's ``model_fields_set`` so
    omitted CLI options can be distinguished from explicit defaults when
    merging against Browser defaults or checking conflicts on a running Browser.
    """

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

    @classmethod
    def from_optional(
        cls,
        *,
        headless: bool | None = None,
        persistent: str | None = None,
        proxy: str | None = None,
        geoip: bool | None = None,
        locale: str | None = None,
        clone_from: str | None = None,
    ) -> BrowserLaunchConfig:
        """Build a ``BrowserLaunchConfig`` preserving only non-None fields as set."""
        fields: _LaunchConfigFields = {}
        if headless is not None:
            fields["headless"] = headless
        if persistent is not None:
            fields["persistent"] = persistent
        if proxy is not None:
            fields["proxy"] = proxy
        if geoip is not None:
            fields["geoip"] = geoip
        if locale is not None:
            fields["locale"] = locale
        if clone_from is not None:
            fields["clone_from"] = clone_from

        return cls.model_validate(fields)

    @property
    def has_explicit_values(self) -> bool:
        """Return True if at least one Browser launch option was explicitly set."""
        return bool(self.model_fields_set)

    def resolve(self, defaults: BrowserLaunchConfig) -> BrowserLaunchConfig:
        """Fill omitted fields from ``defaults`` to produce a concrete config."""
        fields_set = self.model_fields_set
        return BrowserLaunchConfig(
            headless=self.headless if "headless" in fields_set else defaults.headless,
            persistent=(
                self.persistent if "persistent" in fields_set else defaults.persistent
            ),
            proxy=self.proxy if "proxy" in fields_set else defaults.proxy,
            geoip=self.geoip if "geoip" in fields_set else defaults.geoip,
            locale=self.locale if "locale" in fields_set else defaults.locale,
            clone_from=(
                self.clone_from if "clone_from" in fields_set else defaults.clone_from
            ),
        )

    def conflicts_with(self, active: BrowserLaunchConfig) -> list[str]:
        """Return CLI flag names for explicit fields that disagree with ``active``."""
        checks: tuple[_LaunchOptionCheck, ...] = (
            _LaunchOptionCheck("headless", self.headless, active.headless, FLAG_HEADED),
            _LaunchOptionCheck(
                "persistent", self.persistent, active.persistent, FLAG_PERSISTENT
            ),
            _LaunchOptionCheck("proxy", self.proxy, active.proxy, FLAG_PROXY),
            _LaunchOptionCheck("geoip", self.geoip, active.geoip, FLAG_NO_GEOIP),
            _LaunchOptionCheck("locale", self.locale, active.locale, FLAG_LOCALE),
            _LaunchOptionCheck(
                "clone_from", self.clone_from, active.clone_from, FLAG_CLONE_FROM
            ),
        )
        return [
            check.flag
            for check in checks
            if check.field in self.model_fields_set
            and check.requested is not None
            and check.requested != check.current
        ]
