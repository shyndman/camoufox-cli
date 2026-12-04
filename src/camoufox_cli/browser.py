"""Browser manager: launches and manages a Camoufox Browser."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from dataclasses import replace
from typing import NamedTuple

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import Browser, BrowserContext, Page

from .identity import load_or_create, to_launch_kwargs
from .observer import DEFAULT_SETTLE_CONFIG, SettleConfig
from .proxy import parse_proxy_settings
from .refs import RefRegistry
from .snapshots import SnapshotStore
from .types import DEFAULT_SESSION, BrowserLaunchConfig, ProxySettings, Tab

logger = logging.getLogger(__name__)

_MAX_HISTORY = 200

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

    page = await result.new_page()
    return _InitialPage(context=page.context, page=page)


class BrowserManager:
    """Manages the lifecycle, Tabs, refs, and history of a single Browser."""

    session: str = DEFAULT_SESSION
    browser_id: str = DEFAULT_SESSION

    def __init__(
        self,
        persistent: str | None = None,
        proxy: str | None = None,
        geoip: bool = True,
        locale: str | None = None,
        clone_from: str | None = None,
        session: str | None = None,
        browser_id: str | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
    ):
        self.session = session or DEFAULT_SESSION
        self.browser_id = browser_id or self.session
        self._camoufox: AsyncCamoufox | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self.refs: RefRegistry = RefRegistry()
        self.snapshots: SnapshotStore = SnapshotStore(session=session)
        self.settle_config: SettleConfig = settle_config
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
        # Camoufox spoofs history API for anti-fingerprinting,
        # so we track navigation history ourselves.
        self._history: list[str] = []
        self._history_index: int = -1

    async def launch(
        self, config: BrowserLaunchConfig | None = None, *, headless: bool = True
    ) -> None:
        """Launch the Browser once, serializing concurrent launch attempts."""
        async with self._launch_lock:
            if self._camoufox is not None:
                return

            effective = (
                config
                if config is not None
                else replace(self._default_config, headless=headless)
            )
            await self._launch_unlocked(effective)

    async def _launch_unlocked(self, config: BrowserLaunchConfig) -> None:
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
                "Launching Browser session=%s browser=%s "
                + "(headless=%s, persistent=%s, cloned=%s)",
                self.session,
                self.browser_id,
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
            self._page = initial.page
            self._launch_config = config
            logger.info(
                "Browser launched session=%s browser=%s (headless=%s, persistent=%s)",
                self.session,
                self.browser_id,
                config.headless,
                bool(profile_dir),
            )
        except Exception:
            logger.warning(
                "Browser launch failed for session=%s browser=%s; "
                + "rolling back partial state",
                self.session,
                self.browser_id,
                exc_info=True,
            )
            await self._rollback_launch(camoufox if entered else None)
            raise

    async def _prepare_clone_dir(self, clone_from: str) -> str:
        ephemeral_dir = tempfile.mkdtemp(prefix=CLONE_DIR_PREFIX)
        self._ephemeral_dir = ephemeral_dir
        logger.info(
            "Cloning profile %s -> %s for session=%s browser=%s",
            clone_from,
            ephemeral_dir,
            self.session,
            self.browser_id,
        )
        await asyncio.to_thread(_clone_profile_dir, clone_from, ephemeral_dir)
        logger.info(
            "Cloned profile to %s for session=%s browser=%s",
            ephemeral_dir,
            self.session,
            self.browser_id,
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
        failure_label: str,
        clear_snapshots: bool,
    ) -> None:
        if camoufox is not None:
            try:
                _ = await camoufox.__aexit__(None, None, None)
            except Exception:
                logger.warning(
                    "%s (session=%s browser=%s)",
                    failure_label,
                    self.session,
                    self.browser_id,
                    exc_info=True,
                )

        self._camoufox = None
        self._context = None
        self._page = None
        self._launch_config = None
        self._history.clear()
        self._history_index = -1
        self.refs.clear()
        self._cleanup_ephemeral_dir()
        if clear_snapshots:
            self.snapshots.cleanup()

    async def _rollback_launch(self, camoufox: AsyncCamoufox | None) -> None:
        await self._teardown_browser(
            camoufox,
            failure_label="Error closing partial Browser during rollback",
            clear_snapshots=False,
        )

    def _cleanup_ephemeral_dir(self) -> None:
        if self._ephemeral_dir is not None:
            path = self._ephemeral_dir
            shutil.rmtree(path, ignore_errors=True)
            self._ephemeral_dir = None
            logger.info(
                "Removed ephemeral clone dir %s for session=%s browser=%s",
                path,
                self.session,
                self.browser_id,
            )

    def get_page(self) -> Page:
        if self._page is None:
            raise RuntimeError("Browser not launched. Send 'open' command first.")
        return self._page

    def get_context(self) -> BrowserContext:
        if self._context is None:
            raise RuntimeError("Browser not launched. Send 'open' command first.")
        return self._context

    async def get_tabs(self) -> list[Tab]:
        ctx = self.get_context()
        tabs: list[Tab] = []
        for i, p in enumerate(ctx.pages):
            tabs.append(
                {
                    "index": i,
                    "url": p.url,
                    "title": await p.title(),
                    "active": p is self._page,
                }
            )
        return tabs

    async def switch_to_tab(self, index: int) -> Page:
        ctx = self.get_context()
        pages = ctx.pages
        if index < 0 or index >= len(pages):
            raise IndexError(f"Tab index {index} out of range (0-{len(pages) - 1})")

        self._page = pages[index]
        await self._page.bring_to_front()

        logger.info(
            "Switched to tab %d (%s) session=%s browser=%s",
            index,
            self._page.url,
            self.session,
            self.browser_id,
        )
        return self._page

    async def close_current_tab(self) -> None:
        ctx = self.get_context()
        pages = ctx.pages
        if len(pages) <= 1:
            raise RuntimeError(
                "Cannot close the last tab. Use 'close' to shut down the browser."
            )

        current = self._page
        if current in pages:
            # Switch to a neighbor, then close the active tab.
            idx = pages.index(current)
            new_idx = idx - 1 if idx > 0 else 1
            self._page = pages[new_idx]

            await self._page.bring_to_front()
            await current.close()

            logger.info(
                "Closed tab %d; active tab is now %s (session=%s browser=%s)",
                idx,
                self._page.url,
                self.session,
                self.browser_id,
            )
        else:
            # Active tab was closed externally (e.g. a popup called
            # window.close()); it is already gone, so just promote a survivor.
            self._page = pages[-1]
            await self._page.bring_to_front()

            logger.info(
                "Promoted surviving tab %s after external close "
                + "(session=%s browser=%s)",
                self._page.url,
                self.session,
                self.browser_id,
            )

    def push_history(self, url: str) -> None:
        """Record a URL in our navigation history."""
        # Truncate forward history when navigating to a new page
        self._history = self._history[: self._history_index + 1]
        self._history.append(url)
        # Cap history to avoid unbounded growth in long-lived daemons.
        if len(self._history) > _MAX_HISTORY:
            self._history = self._history[-_MAX_HISTORY:]
        self._history_index = len(self._history) - 1

    async def go_back(self) -> str | None:
        """Go back in history. Returns the URL or None if at start."""
        if self._history_index <= 0:
            return None

        self._history_index -= 1
        url = self._history[self._history_index]
        _ = await self.get_page().goto(url, wait_until="domcontentloaded")

        logger.info(
            "Navigated back to %s (session=%s browser=%s)",
            url,
            self.session,
            self.browser_id,
        )
        return url

    async def go_forward(self) -> str | None:
        """Go forward in history. Returns the URL or None if at end."""
        if self._history_index >= len(self._history) - 1:
            return None

        self._history_index += 1
        url = self._history[self._history_index]
        _ = await self.get_page().goto(url, wait_until="domcontentloaded")

        logger.info(
            "Navigated forward to %s (session=%s browser=%s)",
            url,
            self.session,
            self.browser_id,
        )
        return url

    async def close(self) -> None:
        """Close the Browser, delete any ephemeral clone dir, and clear state."""
        async with self._launch_lock:
            was_running = self._camoufox is not None
            await self._teardown_browser(
                self._camoufox,
                failure_label="Error closing browser",
                clear_snapshots=True,
            )
            if was_running:
                logger.info(
                    "Browser closed session=%s browser=%s",
                    self.session,
                    self.browser_id,
                )

    @property
    def is_running(self) -> bool:
        return self._camoufox is not None

    @property
    def launch_config(self) -> BrowserLaunchConfig | None:
        return self._launch_config
