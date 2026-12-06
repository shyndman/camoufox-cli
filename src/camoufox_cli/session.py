"""Session handle: owns isolated Tabs, active Tab, refs, snapshots, and history."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from playwright.async_api import BrowserContext, Page

from .browser import BrowserRuntime
from .launch_config import BrowserLaunchConfig
from .observation import (
    DEFAULT_SETTLE_CONFIG,
    ActionObservation,
    MonotonicClock,
    RefEntry,
    SettleConfig,
    SnapshotOutcome,
    TabObserver,
)
from .types import DEFAULT_SESSION, Tab

logger = logging.getLogger(__name__)

_MAX_HISTORY: int = 200


class Session:
    """Isolated handle owning Tabs, active Tab, refs, snapshots, and history.

    A Standalone Session owns a dedicated ``BrowserRuntime``; a Tenant Session
    borrows a Shared Browser while keeping its own Tab subset, active Tab,
    ARIA refs, snapshot baselines, and navigation history strictly isolated.
    """

    def __init__(
        self,
        *,
        name: str = DEFAULT_SESSION,
        browser: BrowserRuntime | None = None,
        share: str | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
        clock: MonotonicClock = time.monotonic,
        on_last_tab_closed: Callable[[Session], None] | None = None,
    ) -> None:
        self.name: str = name
        self.browser: BrowserRuntime = (
            browser
            if browser is not None
            else BrowserRuntime(browser_id=name, shared=False)
        )
        self.share: str | None = share
        self._observer: TabObserver = TabObserver(
            session=name,
            settle_config=settle_config,
            clock=clock,
        )
        self._on_last_tab_closed: Callable[[Session], None] | None = on_last_tab_closed

        self._tabs: list[Page] = []
        self._active_tab: Page | None = None
        self._last_tab_sig: frozenset[int] | None = None

        # Camoufox spoofs history API for anti-fingerprinting,
        # so we track navigation history per Session ourselves.
        self._history: list[str] = []
        self._history_index: int = -1

    @property
    def browser_id(self) -> str:
        """Backing Browser ID (Session name if Standalone, else share)."""
        return self.browser.browser_id

    @property
    def is_shared(self) -> bool:
        """Whether this Session is attached as a Tenant to a Shared Browser."""
        return self.share is not None

    @property
    def has_tabs(self) -> bool:
        """Whether this Session holds local references to at least one owned Tab."""
        return bool(self._tabs) and self._active_tab is not None

    @property
    def is_running(self) -> bool:
        """Whether the backing Browser is live and this Session owns >= 1 Tab."""
        return self.browser.is_running and self.has_tabs

    def _no_open_tab_error(self) -> RuntimeError:
        """Build the canonical error raised when acting on a Tab-less Session."""
        return RuntimeError(
            f"Session '{self.name}' has no open Tab. Send 'open' command first."
        )

    def live_tabs(self) -> list[Page]:
        """Return this Session's owned Tabs that still exist in the BrowserContext.

        Owned ``Page`` handles can disappear externally (e.g., ``window.close()``
        or user closes a Tab manually), so membership is intersected against
        ``BrowserContext.pages`` rather than trusting ``_tabs`` blindly.
        """
        if not self.browser.is_running:
            return []

        context_pages = self.browser.get_context().pages
        return [p for p in self._tabs if p in context_pages]

    def _require_live_tabs(self) -> list[Page]:
        """Return live owned Tabs or raise the canonical no-open-Tab error.

        Used by Tab-management operations (switching, closing) that must
        reconcile against ``BrowserContext.pages`` because Tabs can be closed
        out-of-band; unlike ``get_page()``, which reads the cached active Tab.
        """
        pages = self.live_tabs()
        if not pages:
            raise self._no_open_tab_error()

        return pages

    def _attach_tab(self, page: Page) -> bool:
        """Register ``page`` as an owned Tab and wire popup/close listeners."""
        if page in self._tabs:
            return False

        self._tabs.append(page)
        page.on("popup", self._on_popup)
        page.on("close", self._on_tab_closed)
        return True

    def _detach_tab(self, page: Page) -> int | None:
        """Remove ``page`` from owned Tabs and detach its popup/close listeners."""
        if page not in self._tabs:
            return None

        idx = self._tabs.index(page)
        _ = self._tabs.pop(idx)
        page.remove_listener("popup", self._on_popup)
        page.remove_listener("close", self._on_tab_closed)
        return idx

    def _detach_all_tabs(self) -> None:
        """Detach and remove every Tab currently owned by this Session."""
        for page in list(self._tabs):
            _ = self._detach_tab(page)

    def _detach_stale_tabs(self, keep: set[Page]) -> None:
        """Detach and remove any owned Tabs not present in ``keep``."""
        for tab in list(self._tabs):
            if tab not in keep:
                _ = self._detach_tab(tab)

    def _select_tab(self, tab: Page) -> bool:
        """Select ``tab`` as active, clearing refs and resetting history if changed."""
        changed = tab is not self._active_tab
        self._active_tab = tab
        if changed:
            self._observer.clear_refs()
            self.reset_history(tab.url)
        return changed

    def _on_popup(self, popup: Page) -> None:
        """Attribute a dynamically opened popup Tab to this Session recursively."""
        if not self.has_tabs:
            return
        if not self._attach_tab(popup):
            return

        logger.info(
            "Attributed popup Tab (%s) to session=%s browser=%s shared=%s "
            + "(owned_tabs=%d)",
            popup.url,
            self.name,
            self.browser_id,
            self.is_shared,
            len(self._tabs),
        )

    def _on_tab_closed(self, page: Page) -> None:
        """Remove an externally closed Tab and select a survivor or tear down."""
        closed_url = page.url
        was_active = page is self._active_tab
        idx = self._detach_tab(page)
        if idx is None:
            return

        if not self._tabs:
            self.clear_local_state()
            logger.info(
                "Last Tab (%s) closed externally for session=%s browser=%s shared=%s",
                closed_url,
                self.name,
                self.browser_id,
                self.is_shared,
            )
            if self._on_last_tab_closed is not None:
                self._on_last_tab_closed(self)
            return

        if was_active:
            next_idx = idx - 1 if idx > 0 else 0
            next_tab = self._tabs[next_idx]
            _ = self._select_tab(next_tab)
            logger.info(
                "Active Tab (%s) closed externally; selected %s "
                + "(session=%s browser=%s shared=%s remaining_tabs=%d)",
                closed_url,
                next_tab.url,
                self.name,
                self.browser_id,
                self.is_shared,
                len(self._tabs),
            )
            return

        logger.info(
            "Non-active Tab (%s) closed externally "
            + "(session=%s browser=%s shared=%s remaining_tabs=%d)",
            closed_url,
            self.name,
            self.browser_id,
            self.is_shared,
            len(self._tabs),
        )

    async def ensure_tab(
        self,
        config: BrowserLaunchConfig | None = None,
    ) -> Page:
        """Return the active Tab, or launch/attach to the Browser to acquire one."""
        if self._active_tab is not None:
            if config is not None:
                self.browser.check_launch_config(config, session_name=self.name)
            return self._active_tab

        page = await self.browser.open_initial_or_new_tab(
            config=config, session_name=self.name
        )
        _ = self._attach_tab(page)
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
        """Return this Session's active Tab, or raise if it has no open Tab.

        Checks local Tab bookkeeping rather than ``live_tabs()`` so callers get
        Playwright's native closed-page errors if an active Tab closed externally.
        """
        if not self.has_tabs or self._active_tab is None:
            raise self._no_open_tab_error()

        return self._active_tab

    def _active_tab_or_none(self) -> Page | None:
        """Return the active Tab if open, else ``None``."""
        return self._active_tab if self.has_tabs else None

    async def observe_action[T](
        self,
        action: Callable[[], Awaitable[T]],
        *,
        should_observe: Callable[[T], bool] | None = None,
    ) -> ActionObservation[T]:
        """Run ``action``, settle the active Tab, and capture its snapshot."""
        return await self._observer.observe_action(
            self._active_tab_or_none,
            action,
            should_observe=should_observe,
        )

    async def capture_snapshot(
        self,
        *,
        selector: str | None = None,
        interactive: bool = False,
    ) -> SnapshotOutcome:
        """Capture an explicit full ARIA snapshot for the active Tab."""
        return await self._observer.capture_snapshot(
            self.get_page(),
            selector=selector,
            interactive=interactive,
        )

    def resolve_ref(self, ref_str: str) -> RefEntry | None:
        """Resolve an ``@ref`` string against the latest captured snapshot."""
        return self._observer.resolve_ref(ref_str)

    def get_context(self) -> BrowserContext:
        """Return the BrowserContext when this Session owns at least one Tab."""
        _ = self.get_page()
        return self.browser.get_context()

    async def get_tabs(self) -> list[Tab]:
        """List only the Tabs owned by this Session, marking the active Tab."""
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

    async def tabs_if_changed(self) -> list[Tab] | None:
        """Return updated Tab metadata only when the live owned Tab set changed.

        Compares object-id signatures across ``live_tabs()`` so callers can
        inject updated Tab listings into command responses without querying Page
        titles on every command.
        """
        if not self.is_running:
            return None

        sig = frozenset(id(p) for p in self.live_tabs())
        if sig == self._last_tab_sig:
            return None

        self._last_tab_sig = sig
        return await self.get_tabs()

    async def switch_to_tab(self, index: int) -> Page:
        """Switch this Session's active Tab to ``index`` within its owned Tabs.

        Side effects:
            - Sets ``_active_tab`` to the target Tab and raises it in the
              Browser window via ``target.bring_to_front()``.
            - When switching to a *different* Tab than currently active, clears
              indexed refs via the Tab observer (ARIA refs belong to the previous
              Tab's DOM) and calls ``self.reset_history(target.url)`` so
              back/forward history starts fresh at the newly active Tab.
              Re-selecting the already active Tab still calls
              ``bring_to_front()`` while preserving refs and history.
        """
        pages = self._require_live_tabs()
        if index < 0 or index >= len(pages):
            raise IndexError(f"Tab index {index} out of range (0-{len(pages) - 1})")

        target = pages[index]
        changed = self._select_tab(target)
        await target.bring_to_front()

        logger.info(
            "Switched to Tab %d (%s) session=%s browser=%s changed=%s",
            index,
            target.url,
            self.name,
            self.browser_id,
            changed,
        )
        return target

    async def close_current_tab(self) -> bool:
        """Close the active Tab. Return True if a Tab survives, False if last Tab."""
        pages = self._require_live_tabs()
        current = self._active_tab
        if current is None or current not in pages:
            return await self._select_after_external_close(pages)

        if len(pages) == 1:
            return await self._close_last_tab(pages[0])

        idx = pages.index(current)
        new_idx = idx - 1 if idx > 0 else 1
        next_tab = pages[new_idx]

        remaining = [p for p in pages if p is not current]
        self._detach_stale_tabs(set(remaining))
        _ = self._select_tab(next_tab)

        await next_tab.bring_to_front()
        await current.close()
        logger.info(
            "Closed Tab %d; active Tab is now %s (session=%s browser=%s)",
            idx,
            next_tab.url,
            self.name,
            self.browser_id,
        )
        return True

    async def _close_last_tab(self, only: Page) -> bool:
        """Close a Session's sole remaining Tab and wipe its local Session state."""
        only_url = only.url
        self._detach_all_tabs()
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

    async def _select_after_external_close(self, pages: list[Page]) -> bool:
        """Recover from external active-Tab closure by selecting the tail Tab."""
        self._detach_stale_tabs(set(pages))

        next_tab = pages[-1]
        _ = self._select_tab(next_tab)

        await next_tab.bring_to_front()
        logger.info(
            "Selected surviving Tab %s after external close (session=%s browser=%s)",
            next_tab.url,
            self.name,
            self.browser_id,
        )
        return True

    async def close_tabs(self) -> None:
        """Close all live Tabs owned by this Session and clear local state."""
        pages = list(self.live_tabs())
        self._detach_all_tabs()
        self._active_tab = None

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
        """Clear Tabs, history, Tab signature, refs, and snapshots."""
        self._detach_all_tabs()
        self._active_tab = None
        self._last_tab_sig = None
        self.reset_history()
        self._observer.cleanup()

    def reset_history(self, current_url: str | None = None) -> None:
        """Reset navigation history, optionally seeding it with ``current_url``."""
        if current_url:
            self._history = [current_url]
            self._history_index = 0
        else:
            self._history.clear()
            self._history_index = -1

    def push_history(self, url: str) -> None:
        """Record a URL in navigation history, capping at ``_MAX_HISTORY``."""
        self._history = self._history[: self._history_index + 1]
        self._history.append(url)

        if len(self._history) > _MAX_HISTORY:
            dropped = len(self._history) - _MAX_HISTORY
            self._history = self._history[-_MAX_HISTORY:]
            logger.warning(
                "Navigation history exceeded %d entries for session=%s browser=%s; "
                + "dropped %d oldest entry(s)",
                _MAX_HISTORY,
                self.name,
                self.browser_id,
                dropped,
            )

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
