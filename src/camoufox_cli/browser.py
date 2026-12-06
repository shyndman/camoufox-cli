"""Browser runtime: launches and owns a single Camoufox Browser process and context."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from typing import NamedTuple

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import Browser, BrowserContext, Page

from .identity import load_or_create, to_launch_kwargs
from .proxy import parse_proxy_settings
from .types import (
    DEFAULT_SESSION,
    BrowserLaunchConfig,
    BrowserLaunchOptions,
    ProxySettings,
)

logger = logging.getLogger(__name__)

# Firefox's profile-in-use markers. `lock` is a symlink to "<ip>:+<pid>" that
# never resolves to a real path, and both files are meaningless outside the
# process that wrote them — a clone must start unlocked, so neither is copied.
PROFILE_LOCK_FILES: frozenset[str] = frozenset({"lock", ".parentlock"})
CLONE_DIR_PREFIX: str = "camoufox-cli-clone-"


def _ensure_browser_installed() -> None:
    """Check that the Camoufox browser binary is installed, raise if not."""
    try:
        from camoufox.pkgman import get_path

        _ = get_path("camoufox")
    except Exception:
        raise RuntimeError(
            "Browser not found. Run `camoufox-cli install` to download it."
        ) from None


def _clone_profile_dir(source_dir: str, target_dir: str) -> None:
    """Copy a persistent profile directory without Firefox lock files."""
    # symlinks=True copies links as links instead of resolving them: an unclean
    # shutdown leaves a dangling `lock` symlink, and following it raises
    # shutil.Error during copytree.
    _ = shutil.copytree(
        source_dir,
        target_dir,
        symlinks=True,
        ignore=shutil.ignore_patterns(*PROFILE_LOCK_FILES),
        dirs_exist_ok=True,
    )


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


def _validate_launch_config(config: BrowserLaunchConfig) -> None:
    if config.clone_from is not None and config.persistent is not None:
        raise ValueError("--clone-from conflicts with --persistent/--user-data-dir")
    if config.clone_from is not None and not os.path.isdir(config.clone_from):
        raise FileNotFoundError(
            f"Clone source profile directory not found: {config.clone_from}"
        )


class _InitialPage(NamedTuple):
    context: BrowserContext
    page: Page


async def _resolve_initial_context_page(
    result: Browser | BrowserContext,
) -> _InitialPage:
    if isinstance(result, BrowserContext):
        pages = result.pages
        page = pages[0] if pages else await result.new_page()
        return _InitialPage(context=result, page=page)

    # Create one explicit BrowserContext in non-persistent mode so multiple Tabs
    # share cookies/storage and closing the initial Tab does not close the context.
    context = await result.new_context()
    page = await context.new_page()
    return _InitialPage(context=context, page=page)


class BrowserRuntime:
    """Manages the process, BrowserContext, and profile lifecycle of one Browser."""

    def __init__(
        self,
        *,
        browser_id: str = DEFAULT_SESSION,
        shared: bool = False,
        persistent: str | None = None,
        proxy: str | None = None,
        geoip: bool = True,
        locale: str | None = None,
        clone_from: str | None = None,
    ) -> None:
        self.browser_id: str = browser_id
        self.shared: bool = shared
        self._camoufox: AsyncCamoufox | None = None
        self._context: BrowserContext | None = None
        self._default_config: BrowserLaunchConfig = BrowserLaunchConfig(
            persistent=persistent,
            proxy=proxy,
            geoip=geoip,
            locale=locale,
            clone_from=clone_from,
        )
        self._launch_config: BrowserLaunchConfig | None = None
        self._ephemeral_dir: str | None = None
        self._launch_lock: asyncio.Lock = asyncio.Lock()

    def check_launch_options(
        self,
        options: BrowserLaunchOptions,
        *,
        session_name: str | None = None,
    ) -> None:
        """Fail loudly if explicit ``options`` conflict with active Browser config."""
        active = self._launch_config
        if active is None:
            return

        conflicts = options.conflicts_with(active)
        target_session = session_name or self.browser_id

        if conflicts:
            logger.warning(
                "Rejected conflicting launch flags (%s) "
                + "for session=%s browser=%s shared=%s",
                ", ".join(conflicts),
                target_session,
                self.browser_id,
                self.shared,
            )
            raise LaunchConfigConflictError(
                browser_id=self.browser_id,
                shared=self.shared,
                conflicts=tuple(conflicts),
            )

        if options.has_explicit_values:
            logger.debug(
                "Validated matching launch flags for session=%s browser=%s shared=%s",
                target_session,
                self.browser_id,
                self.shared,
            )

    async def open_initial_or_new_tab(
        self,
        launch_options: BrowserLaunchOptions | None = None,
        *,
        session_name: str | None = None,
    ) -> Page:
        """Launch the Browser if stopped and return the initial Tab, else open a Tab."""
        async with self._launch_lock:
            if self._camoufox is None:
                effective = (
                    launch_options.resolve(self._default_config)
                    if launch_options is not None
                    else self._default_config
                )
                return await self._launch_unlocked(effective)

            if launch_options is not None:
                self.check_launch_options(launch_options, session_name=session_name)

            page = await self.get_context().new_page()
            logger.info(
                "Opened new Tab in Browser browser=%s shared=%s",
                self.browser_id,
                self.shared,
            )
            return page

    async def _launch_unlocked(self, config: BrowserLaunchConfig) -> Page:
        _ensure_browser_installed()
        _validate_launch_config(config)

        camoufox: AsyncCamoufox | None = None
        entered = False
        try:
            profile_dir = (
                await self._prepare_clone_dir(config.clone_from)
                if config.clone_from is not None
                else config.persistent
            )
            kwargs = await self._build_launch_kwargs(config, profile_dir=profile_dir)

            logger.info(
                "Launching Browser browser=%s shared=%s "
                + "(headless=%s, persistent=%s, cloned=%s)",
                self.browser_id,
                self.shared,
                config.headless,
                bool(config.persistent),
                config.clone_from is not None,
            )
            camoufox = AsyncCamoufox(**kwargs)
            result = await camoufox.__aenter__()
            entered = True

            initial = await _resolve_initial_context_page(result)
            self._camoufox = camoufox
            self._context = initial.context
            self._launch_config = config
            logger.info(
                "Browser launched browser=%s shared=%s (headless=%s, persistent=%s, "
                + "proxy=%s, geoip=%s, locale=%s, cloned=%s)",
                self.browser_id,
                self.shared,
                config.headless,
                bool(profile_dir),
                bool(config.proxy),
                config.geoip,
                config.locale,
                config.clone_from is not None,
            )
            return initial.page
        except Exception:
            logger.warning(
                "Browser launch failed for browser=%s shared=%s; "
                + "rolling back partial state",
                self.browser_id,
                self.shared,
                exc_info=True,
            )
            await self._rollback_launch(camoufox if entered else None)
            raise

    async def _prepare_clone_dir(self, clone_from: str) -> str:
        ephemeral_dir = tempfile.mkdtemp(prefix=CLONE_DIR_PREFIX)
        self._ephemeral_dir = ephemeral_dir

        logger.info(
            "Cloning profile %s -> %s for browser=%s shared=%s",
            clone_from,
            ephemeral_dir,
            self.browser_id,
            self.shared,
        )
        await asyncio.to_thread(_clone_profile_dir, clone_from, ephemeral_dir)
        logger.info(
            "Cloned profile to %s for browser=%s shared=%s",
            ephemeral_dir,
            self.browser_id,
            self.shared,
        )
        return ephemeral_dir

    async def _build_launch_kwargs(
        self, config: BrowserLaunchConfig, *, profile_dir: str | None
    ) -> dict[str, object]:
        kwargs: dict[str, object] = {"headless": config.headless}
        proxy_settings: ProxySettings | None = None
        if config.proxy:
            proxy_settings = parse_proxy_settings(config.proxy)
            kwargs["proxy"] = proxy_settings
            if config.geoip:
                kwargs["geoip"] = True

        if profile_dir:
            # Persistent identity: freeze fingerprint/OS on first launch; reload
            # it on subsequent launches. CLI-passed locale / proxy-derived geo
            # overwrite the stored values so the file tracks current intent.
            os.makedirs(profile_dir, exist_ok=True)
            identity = await asyncio.to_thread(
                load_or_create,
                profile_dir,
                config.locale,
                config.proxy,
                config.geoip,
            )
            kwargs.update(to_launch_kwargs(identity))
            kwargs["persistent_context"] = True
            kwargs["user_data_dir"] = profile_dir
        elif config.locale:
            locales = [s.strip() for s in config.locale.split(",") if s.strip()]
            if locales:
                kwargs["locale"] = locales if len(locales) > 1 else locales[0]

        return kwargs

    async def _teardown_browser(
        self,
        camoufox: AsyncCamoufox | None,
        *,
        teardown_reason: str,
    ) -> None:
        if camoufox is not None:
            try:
                _ = await camoufox.__aexit__(None, None, None)
            except Exception:
                logger.warning(
                    "Error closing Browser during %s (browser=%s shared=%s)",
                    teardown_reason,
                    self.browser_id,
                    self.shared,
                    exc_info=True,
                )

        self._camoufox = None
        self._context = None
        self._launch_config = None
        self._cleanup_ephemeral_dir()

    async def _rollback_launch(self, camoufox: AsyncCamoufox | None) -> None:
        await self._teardown_browser(
            camoufox,
            teardown_reason="launch rollback",
        )

    def _cleanup_ephemeral_dir(self) -> None:
        if self._ephemeral_dir is not None:
            path = self._ephemeral_dir
            shutil.rmtree(path, ignore_errors=True)
            self._ephemeral_dir = None
            logger.info(
                "Removed ephemeral clone dir %s for browser=%s shared=%s",
                path,
                self.browser_id,
                self.shared,
            )

    def get_context(self) -> BrowserContext:
        """Return the BrowserContext, or raise if the Browser has not launched."""
        if self._context is None:
            raise RuntimeError("Browser not launched. Send 'open' command first.")
        return self._context

    async def close(self) -> None:
        """Close the Browser, delete any ephemeral clone dir, and clear state."""
        async with self._launch_lock:
            was_running = self._camoufox is not None
            await self._teardown_browser(
                self._camoufox,
                teardown_reason="close",
            )
            if was_running:
                logger.info(
                    "Browser closed browser=%s shared=%s",
                    self.browser_id,
                    self.shared,
                )

    @property
    def is_running(self) -> bool:
        return self._camoufox is not None and self._context is not None

    @property
    def launch_config(self) -> BrowserLaunchConfig | None:
        return self._launch_config
