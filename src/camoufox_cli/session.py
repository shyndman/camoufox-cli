"""Session handle: owns isolated Tabs, active Tab, refs, snapshots, and history."""

from __future__ import annotations

import logging

from playwright.async_api import BrowserContext, Page

from .browser import BrowserRuntime
from .observer import DEFAULT_SETTLE_CONFIG, SettleConfig
from .refs import RefRegistry
from .snapshots import SnapshotStore
from .types import DEFAULT_SESSION, BrowserLaunchConfig, Tab

logger = logging.getLogger(__name__)

_MAX_HISTORY: int = 200


class Session:
    """Isolated handle owning Tabs, active Tab, refs, snapshots, and history."""

    def __init__(
        self,
        *,
        name: str = DEFAULT_SESSION,
        browser: BrowserRuntime | None = None,
        share: str | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
    ) -> None:
        self.name: str = name
        self.browser: BrowserRuntime = (
            browser
            if browser is not None
            else BrowserRuntime(browser_id=name, shared=False)
        )
        self.share: str | None = share
        self.refs: RefRegistry = RefRegistry()
        self.snapshots: SnapshotStore = SnapshotStore(session=name)
        self.settle_config: SettleConfig = settle_config
        self._tabs: list[Page] = []
        self._active_tab: Page | None = None
        # Camoufox spoofs history API for anti-fingerprinting,
        # so we track navigation history per Session ourselves.
        self._history: list[str] = []
        self._history_index: int = -1

    @property
    def browser_id(self) -> str:
        return self.browser.browser_id

    @property
    def is_shared(self) -> bool:
        return self.share is not None

    @property
    def has_tabs(self) -> bool:
        return bool(self._tabs) and self._active_tab is not None

    @property
    def is_running(self) -> bool:
        return self.browser.is_running and self.has_tabs

    def live_tabs(self) -> list[Page]:
        """Return this Session's owned Tabs that still exist in the BrowserContext."""
        if not self.browser.is_running:
            return []
        context_pages = self.browser.get_context().pages
        return [p for p in self._tabs if p in context_pages]

    async def ensure_tab(
        self, config: BrowserLaunchConfig | None = None, *, headless: bool = True
    ) -> Page:
        """Return the active Tab, or launch/attach to the Browser to acquire one."""
        if self._active_tab is not None:
            return self._active_tab

        page = await self.browser.open_initial_or_new_tab(
            config=config, headless=headless
        )
        self._tabs.append(page)
        self._active_tab = page

        logger.info(
            "Assigned Tab to session=%s browser=%s shared=%s (owned_tabs=%d)",
            self.name,
            self.browser_id,
            self.is_shared,
            len(self._tabs),
        )
        return page

    def get_page(self) -> Page:
        """Return this Session's active Tab, or raise if it has no open Tab."""
        if self._active_tab is None:
            raise RuntimeError(
                f"Session '{self.name}' has no open Tab. Send 'open' command first."
            )
        return self._active_tab

    def get_context(self) -> BrowserContext:
        """Return the BrowserContext when this Session owns at least one Tab."""
        if not self.has_tabs:
            raise RuntimeError(
                f"Session '{self.name}' has no open Tab. Send 'open' command first."
            )
        return self.browser.get_context()

    async def get_tabs(self) -> list[Tab]:
        """List only the Tabs owned by this Session."""
        _ = self.get_context()
        tabs: list[Tab] = []
        for i, p in enumerate(self.live_tabs()):
            tabs.append(
                {
                    "index": i,
                    "url": p.url,
                    "title": await p.title(),
                    "active": p is self._active_tab,
                }
            )
        return tabs

    async def switch_to_tab(self, index: int) -> Page:
        """Switch this Session's active Tab to ``index`` within its owned Tabs."""
        pages = self.live_tabs()
        if not pages:
            raise RuntimeError(
                f"Session '{self.name}' has no open Tab. Send 'open' command first."
            )
        if index < 0 or index >= len(pages):
            raise IndexError(f"Tab index {index} out of range (0-{len(pages) - 1})")

        target = pages[index]
        changed = target is not self._active_tab
        self._active_tab = target
        await target.bring_to_front()

        if changed:
            self.refs.clear()
            self.reset_history(target.url)

        logger.info(
            "Switched to Tab %d (%s) session=%s browser=%s",
            index,
            target.url,
            self.name,
            self.browser_id,
        )
        return target

    async def close_current_tab(self) -> bool:
        """Close the active Tab. Return True if a Tab survives, False if last Tab."""
        pages = self.live_tabs()
        if not pages:
            raise RuntimeError(
                f"Session '{self.name}' has no open Tab. Send 'open' command first."
            )

        current = self._active_tab
        if current is None or current not in pages:
            return await self._promote_after_external_close(pages)

        if len(pages) == 1:
            only = pages[0]
            only_url = only.url
            self._tabs.clear()
            self._active_tab = None

            await only.close()
            self.clear_local_state()
            logger.info(
                "Closed last Tab (%s) session=%s browser=%s",
                only_url,
                self.name,
                self.browser_id,
            )
            return False

        idx = pages.index(current)
        new_idx = idx - 1 if idx > 0 else 1
        survivor = pages[new_idx]

        self._tabs = [p for p in pages if p is not current]
        self._active_tab = survivor
        self.refs.clear()
        self.reset_history(survivor.url)

        await survivor.bring_to_front()
        await current.close()
        logger.info(
            "Closed Tab %d; active Tab is now %s (session=%s browser=%s)",
            idx,
            survivor.url,
            self.name,
            self.browser_id,
        )
        return True

    async def _promote_after_external_close(self, pages: list[Page]) -> bool:
        survivor = pages[-1]
        self._tabs = list(pages)
        self._active_tab = survivor
        self.refs.clear()
        self.reset_history(survivor.url)

        await survivor.bring_to_front()
        logger.info(
            "Promoted surviving Tab %s after external close (session=%s browser=%s)",
            survivor.url,
            self.name,
            self.browser_id,
        )
        return True

    async def close_tabs(self) -> None:
        """Close all live Tabs owned by this Session and clear local state."""
        pages = list(self.live_tabs())
        for page in pages:
            try:
                await page.close()
            except Exception:
                logger.warning(
                    "Error closing Tab %s for session=%s browser=%s",
                    page.url,
                    self.name,
                    self.browser_id,
                    exc_info=True,
                )

        self.clear_local_state()
        logger.info(
            "Closed %d owned Tab(s) for session=%s browser=%s",
            len(pages),
            self.name,
            self.browser_id,
        )

    def clear_local_state(self) -> None:
        """Clear Tabs, history, refs, and snapshot baselines owned by this Session."""
        self._tabs.clear()
        self._active_tab = None
        self._history.clear()
        self._history_index = -1
        self.refs.clear()
        self.snapshots.cleanup()

    def reset_history(self, current_url: str | None = None) -> None:
        """Reset navigation history, optionally seeding it with ``current_url``."""
        if current_url:
            self._history = [current_url]
            self._history_index = 0
        else:
            self._history.clear()
            self._history_index = -1

    def push_history(self, url: str) -> None:
        """Record a URL in this Session's navigation history."""
        self._history = self._history[: self._history_index + 1]
        self._history.append(url)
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
            self.name,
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
            self.name,
            self.browser_id,
        )
        return url

    async def close(self) -> None:
        """Tear down this Session (closing its Standalone Browser if unshared)."""
        if self.share is None:
            self.clear_local_state()
            await self.browser.close()
        else:
            await self.close_tabs()
