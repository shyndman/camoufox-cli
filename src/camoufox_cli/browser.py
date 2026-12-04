"""Browser manager: launches and manages Camoufox instance."""

from __future__ import annotations

import logging
import os

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import BrowserContext, Page

from .identity import load_or_create, to_launch_kwargs
from .observer import DEFAULT_SETTLE_CONFIG, SettleConfig
from .proxy import parse_proxy_settings
from .refs import RefRegistry
from .snapshots import SnapshotStore
from .types import ProxySettings, Tab

logger = logging.getLogger(__name__)

_MAX_HISTORY = 200


def _ensure_browser_installed() -> None:
    """Check that the Camoufox browser binary is installed, raise if not."""
    try:
        from camoufox.pkgman import get_path

        _ = get_path("camoufox")
    except Exception:
        raise RuntimeError(
            "Browser not found. Run `camoufox-cli install` to download it."
        ) from None


class BrowserManager:
    def __init__(
        self,
        persistent: str | None = None,
        proxy: str | None = None,
        geoip: bool = True,
        locale: str | None = None,
        session: str | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
    ):
        self._camoufox: AsyncCamoufox | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self.refs: RefRegistry = RefRegistry()
        self.snapshots: SnapshotStore = SnapshotStore(session=session)
        self.settle_config: SettleConfig = settle_config
        self._headless: bool = True
        self._persistent: str | None = persistent
        self._proxy: str | None = proxy
        self._geoip: bool = geoip
        self._locale: str | None = locale
        # Camoufox spoofs history API for anti-fingerprinting,
        # so we track navigation history ourselves.
        self._history: list[str] = []
        self._history_index: int = -1

    async def launch(self, headless: bool = True) -> None:
        if self._camoufox is not None:
            return
        self._headless = headless

        _ensure_browser_installed()

        kwargs: dict[str, object] = {"headless": headless}
        proxy_settings: ProxySettings | None = None
        if self._proxy:
            proxy_settings = parse_proxy_settings(self._proxy)
            kwargs["proxy"] = proxy_settings
            if self._geoip:
                kwargs["geoip"] = True

        if self._persistent:
            # Persistent identity: freeze fingerprint/OS on first launch; reload
            # it on subsequent launches. CLI-passed locale / proxy-derived geo
            # overwrite the stored values so the file tracks current intent.
            os.makedirs(self._persistent, exist_ok=True)
            identity = load_or_create(
                self._persistent,
                locale=self._locale,
                proxy=self._proxy,
                geoip=self._geoip,
            )
            kwargs.update(to_launch_kwargs(identity))
            kwargs["persistent_context"] = True
            kwargs["user_data_dir"] = self._persistent
        elif self._locale:
            # Non-persistent path: locale is a one-shot override, no identity file.
            locales = [s.strip() for s in self._locale.split(",") if s.strip()]
            if locales:
                kwargs["locale"] = locales if len(locales) > 1 else locales[0]

        camoufox = AsyncCamoufox(**kwargs)
        result = await camoufox.__aenter__()
        self._camoufox = camoufox

        if isinstance(result, BrowserContext):
            # persistent_context returns BrowserContext directly
            self._context = result
            pages = self._context.pages
            self._page = pages[0] if pages else await self._context.new_page()
        else:
            # Normal mode: result is Browser, new_page() creates default context + page
            self._page = await result.new_page()
            self._context = self._page.context

        logger.info(
            "Browser launched (headless=%s, persistent=%s)",
            headless,
            bool(self._persistent),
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

        logger.info("Switched to tab %d (%s)", index, self._page.url)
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

            logger.info("Closed tab %d; active tab is now %s", idx, self._page.url)
        else:
            # Active tab was closed externally (e.g. a popup called
            # window.close()); it is already gone, so just promote a survivor.
            self._page = pages[-1]
            await self._page.bring_to_front()

            logger.info(
                "Promoted surviving tab %s after external close", self._page.url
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

        logger.info("Navigated back to %s", url)
        return url

    async def go_forward(self) -> str | None:
        """Go forward in history. Returns the URL or None if at end."""
        if self._history_index >= len(self._history) - 1:
            return None

        self._history_index += 1
        url = self._history[self._history_index]
        _ = await self.get_page().goto(url, wait_until="domcontentloaded")

        logger.info("Navigated forward to %s", url)
        return url

    async def close(self) -> None:
        if self._camoufox is not None:
            try:
                _ = await self._camoufox.__aexit__(None, None, None)
            except Exception:
                logger.warning("Error closing browser", exc_info=True)
            self._camoufox = None
            self._context = None
            self._page = None
            self._history.clear()
            self._history_index = -1
            logger.info("Browser closed")
        self.refs.clear()
        self.snapshots.cleanup()

    @property
    def is_running(self) -> bool:
        return self._camoufox is not None
