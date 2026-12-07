"""Persistent identity: freeze fingerprint/OS into a persistent dir.

When a user launches with ``--persistent <dir>``, a ``camoufox-cli.json`` file
is written on first launch capturing the generated fingerprint, OS, locale,
and derived timezone/geolocation. Subsequent launches reload it so the browser
reports the same device identity to every site.

Fingerprint/OS/canvas+font seeds are frozen for the lifetime of the identity.
User-controllable fields (locale; proxy-derived timezone/geolocation) are
updated to match the command line whenever it's explicitly passed — so the
stored identity always reflects the most recent intent.
"""

from __future__ import annotations

import datetime
import logging
import random
import sys
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue

logger = logging.getLogger(__name__)

IDENTITY_FILENAME = "camoufox-cli.json"
IDENTITY_VERSION = 1


class Geo(BaseModel):
    """Proxy-derived geolocation. Feeds ``Config`` via ``_merge_geo``."""

    timezone: str
    latitude: float
    longitude: float
    accuracy: float | None = None


class Config(BaseModel):
    """Camoufox ``config`` kwarg, also persisted inside the identity file.

    Field names are Python-legal; the colon-bearing wire keys are aliases.
    ``populate_by_name=True`` lets us construct with either; ``extra="allow"``
    preserves any Camoufox config keys we don't model. Serialize for Camoufox /
    disk with ``model_dump(by_alias=True, exclude_none=True)``.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(
        populate_by_name=True, extra="allow"
    )

    canvas_aa_offset: int | None = Field(
        default=None,
        validation_alias="canvas:aaOffset",
        serialization_alias="canvas:aaOffset",
    )
    canvas_aa_cap_offset: bool | None = Field(
        default=None,
        validation_alias="canvas:aaCapOffset",
        serialization_alias="canvas:aaCapOffset",
    )
    fonts_spacing_seed: int | None = Field(
        default=None,
        validation_alias="fonts:spacing_seed",
        serialization_alias="fonts:spacing_seed",
    )
    timezone: str | None = None
    geolocation_latitude: float | None = Field(
        default=None,
        validation_alias="geolocation:latitude",
        serialization_alias="geolocation:latitude",
    )
    geolocation_longitude: float | None = Field(
        default=None,
        validation_alias="geolocation:longitude",
        serialization_alias="geolocation:longitude",
    )
    geolocation_accuracy: float | None = Field(
        default=None,
        validation_alias="geolocation:accuracy",
        serialization_alias="geolocation:accuracy",
    )


class Identity(BaseModel):
    """Frozen device identity for a ``--persistent`` directory."""

    version: int = IDENTITY_VERSION
    created_at: str
    os: str
    locale: str | None = None
    # fpgen fingerprint dict from camoufox.fingerprints.generate_fingerprint().
    # Opaque to us — persisted as JSON and passed straight back to Camoufox.
    fingerprint: dict[str, JsonValue]
    config: Config = Field(default_factory=Config)


def _host_os() -> str:
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _identity_path(persistent_dir: str) -> Path:
    return Path(persistent_dir) / IDENTITY_FILENAME


def _write(path: Path, identity: Identity) -> None:
    _ = path.write_text(
        identity.model_dump_json(by_alias=True, exclude_none=True, indent=2)
    )


def load_or_create(
    persistent_dir: str,
    locale: str | None,
    proxy: str | None,
    geoip: bool,
) -> Identity:
    """Return the identity for this persistent directory.

    On first launch, generates and writes a fresh fpgen fingerprint, random
    canvas/font seeds, optional proxy-derived GeoIP, and locale. On subsequent
    launches, reloads ``<persistent_dir>/camoufox-cli.json`` and applies any
    explicit CLI overrides (``--locale``; ``--proxy`` + geoip).
    """
    path = _identity_path(persistent_dir)

    if path.exists():
        logger.info("Loading existing persistent identity from %s", path)
        identity = Identity.model_validate_json(path.read_text())

        if _apply_cli_overrides(identity, locale, proxy, geoip):
            logger.info("Persisting CLI overrides to identity at %s", path)
            _write(path, identity)

        return identity

    from camoufox.fingerprints import generate_fingerprint

    os_ = _host_os()
    logger.info("Generating new persistent identity for os=%s at %s", os_, path)
    fp = generate_fingerprint(os=os_)

    config = Config(
        canvas_aa_offset=random.randint(-50, 50),
        canvas_aa_cap_offset=bool(random.randint(0, 1)),
        fonts_spacing_seed=random.randint(0, 2**32 - 1),
    )

    if proxy and geoip:
        _ = _merge_geo(config, _geolocate_proxy(proxy))

    identity = Identity(
        created_at=datetime.datetime.now(datetime.UTC).isoformat(),
        os=os_,
        locale=locale,
        fingerprint=fp,
        config=config,
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, identity)
    logger.info("Saved new persistent identity to %s", path)
    return identity


def _apply_cli_overrides(
    identity: Identity,
    locale: str | None,
    proxy: str | None,
    geoip: bool,
) -> bool:
    """Mutate identity with CLI-passed values. Return True if anything changed."""
    changed = False

    if locale is not None and identity.locale != locale:
        logger.info("Updating identity locale from %r to %r", identity.locale, locale)
        identity.locale = locale
        changed = True

    if proxy and geoip:
        derived = _geolocate_proxy(proxy)
        if derived and _merge_geo(identity.config, derived):
            changed = True

    return changed


def _merge_geo(config: Config, derived: Geo | None) -> bool:
    """Merge proxy-derived geo into config. Return True if anything changed."""
    if not derived:
        return False

    changed = False

    if derived.timezone and config.timezone != derived.timezone:
        config.timezone = derived.timezone
        changed = True

    if config.geolocation_latitude != derived.latitude:
        config.geolocation_latitude = derived.latitude
        changed = True

    if config.geolocation_longitude != derived.longitude:
        config.geolocation_longitude = derived.longitude
        changed = True

    if derived.accuracy is not None and config.geolocation_accuracy != derived.accuracy:
        config.geolocation_accuracy = derived.accuracy
        changed = True

    return changed


def to_launch_kwargs(identity: Identity) -> dict[str, object]:
    """Translate identity into kwargs for Camoufox(**kwargs).

    Returns fingerprint/os/config (always) and locale (when set). Does NOT
    set persistent_context/user_data_dir — the caller handles those.
    """
    kwargs: dict[str, object] = {
        "fingerprint": identity.fingerprint,
        "os": identity.os,
        "config": identity.config.model_dump(by_alias=True, exclude_none=True),
    }

    if identity.locale:
        parts = [s.strip() for s in identity.locale.split(",") if s.strip()]
        if parts:
            kwargs["locale"] = parts if len(parts) > 1 else parts[0]

    return kwargs


def _geolocate_proxy(proxy_url: str) -> Geo | None:
    """Return the proxy's public-IP geolocation, or None if anything fails."""
    try:
        from camoufox.geolocation import get_geolocation
        from camoufox.ip import public_ip
    except Exception:
        logger.warning(
            "GeoIP dependencies unavailable; skipping proxy geolocation",
            exc_info=True,
        )
        return None

    try:
        ip = public_ip(_proxy_url_with_auth(proxy_url))
        geo = get_geolocation(ip)
        logger.info(
            "Resolved proxy geolocation timezone=%s lat=%s lon=%s",
            geo.timezone,
            geo.latitude,
            geo.longitude,
        )
        return Geo(
            timezone=geo.timezone,
            latitude=geo.latitude,
            longitude=geo.longitude,
            accuracy=geo.accuracy if geo.accuracy else None,
        )
    except Exception:
        logger.warning("Proxy geolocation lookup failed", exc_info=True)
        return None


def _proxy_url_with_auth(proxy_url: str) -> str:
    """Rebuild proxy URL as scheme://user:pass@host:port for public_ip()."""
    from urllib.parse import quote, urlparse

    from .proxy import parse_proxy_settings

    settings = parse_proxy_settings(proxy_url)
    parsed = urlparse(settings["server"])
    if "username" in settings:
        user = quote(settings["username"], safe="")
        password = quote(settings.get("password", ""), safe="")
        return f"{parsed.scheme}://{user}:{password}@{parsed.netloc}"
    return settings["server"]
