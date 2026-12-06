"""Shared in-memory fake Browser adapter for unit and daemon tests."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from typing import cast

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from camoufox_cli.browser import (
    BrowserLaunchRequest,
    BrowserLaunchResult,
)
from camoufox_cli.launch_config import BrowserLaunchConfig
from camoufox_cli.observation import SettleConfig

FAST_SETTLE_CONFIG: SettleConfig = SettleConfig(
    detection_ms=0,
    quiet_ms=0,
    max_wait_ms=0,
    poll_ms=0,
)

_CLOSED_TAB_ERROR: str = "Target page, context or browser has been closed"
_DEFAULT_TAB_URL: str = "about:blank"


class FakeLocator:
    """In-memory stand-in for Playwright ``Locator``."""

    def __init__(self, tab: FakeTab, selector: str) -> None:
        self._tab: FakeTab = tab
        self.selector: str = selector

    async def aria_snapshot(self, *, mode: str = "default") -> str:
        del mode
        return self._tab.aria_snapshot


class FakeTab:
    """In-memory stand-in for a Playwright ``Page`` (Tab).

    Does not use ``__slots__`` so ``TabObserver``'s ``WeakKeyDictionary``
    can hold weak references to instances.
    """

    def __init__(
        self,
        context: FakeBrowserContext,
        url: str = _DEFAULT_TAB_URL,
        *,
        title: str | None = None,
    ) -> None:
        self._context: FakeBrowserContext = context
        self.url: str = url
        self._title: str = title if title is not None else f"Title:{url}"
        self._aria_snapshot_override: str | None = None
        self._doc_id: str | None = None
        self.closed: bool = False
        self.brought_to_front_count: int = 0
        self.main_frame: object = object()
        self._closed_event: asyncio.Event = asyncio.Event()
        self._listeners: dict[str, list[Callable[[Page], object]]] = {}

    @property
    def aria_snapshot(self) -> str:
        if self._aria_snapshot_override is not None:
            return self._aria_snapshot_override
        return f'- heading "{self._title}" [ref=e1]'

    def on(self, event: str, fn: Callable[[Page], object]) -> None:
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Callable[[Page], object]) -> None:
        listeners = self._listeners.get(event)
        if listeners and fn in listeners:
            listeners.remove(fn)

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, []))

    def emit_popup(
        self,
        url: str = "https://popup.test",
        *,
        title: str | None = None,
    ) -> FakeTab:
        popup = FakeTab(self._context, url=url, title=title)
        self._context.register_tab(popup)
        for fn in list(self._listeners.get("popup", [])):
            _ = fn(cast(Page, cast(object, popup)))
        return popup

    def close_externally(self) -> None:
        self.closed = True
        self._closed_event.set()
        self._context.unregister_tab(self)
        for fn in list(self._listeners.get("close", [])):
            _ = fn(cast(Page, cast(object, self)))

    def _require_open(self) -> None:
        if self.closed:
            raise PlaywrightError(_CLOSED_TAB_ERROR)

    async def goto(self, url: str, *, wait_until: str = "load") -> None:
        del wait_until
        self._require_open()
        await self._context.run_goto_hook(self, url)
        self._require_open()
        self.url = url
        self._title = f"Title:{url}"
        self._doc_id = None

    async def title(self) -> str:
        self._require_open()
        return self._title

    async def bring_to_front(self) -> None:
        self._require_open()
        self.brought_to_front_count += 1

    async def close(self) -> None:
        self.close_externally()

    async def evaluate(self, js: str, arg: object = None) -> object:
        self._require_open()
        if isinstance(arg, list):
            items = cast(list[object], arg)
            if len(items) == 2:
                if self._doc_id is None:
                    self._doc_id = str(items[1]) if items[1] else uuid.uuid4().hex
                return self._doc_id
        if isinstance(arg, str) and "idleMs" in js:
            return {"count": 0, "idleMs": -1}
        return None

    async def wait_for_timeout(self, timeout_ms: float) -> None:
        self._require_open()
        if timeout_ms <= 0:
            return
        with contextlib.suppress(TimeoutError):
            _ = await asyncio.wait_for(
                self._closed_event.wait(),
                timeout=timeout_ms / 1000.0,
            )
        self._require_open()

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: float | None = None
    ) -> None:
        del state, timeout
        self._require_open()

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


class FakeBrowserContext:
    """In-memory stand-in for Playwright ``BrowserContext``."""

    def __init__(
        self,
        *,
        on_goto: Callable[[FakeTab, str], Awaitable[None]] | None = None,
    ) -> None:
        self._tabs: list[FakeTab] = []
        self._all_tabs: list[FakeTab] = []
        self._on_goto: Callable[[FakeTab, str], Awaitable[None]] | None = on_goto

    @property
    def pages(self) -> list[FakeTab]:
        return list(self._tabs)

    @property
    def all_tabs(self) -> list[FakeTab]:
        return list(self._all_tabs)

    def register_tab(self, tab: FakeTab) -> None:
        if tab not in self._tabs:
            self._tabs.append(tab)
        if tab not in self._all_tabs:
            self._all_tabs.append(tab)

    def unregister_tab(self, tab: FakeTab) -> None:
        if tab in self._tabs:
            self._tabs.remove(tab)

    async def new_page(self) -> FakeTab:
        tab = FakeTab(self)
        self.register_tab(tab)
        return tab

    async def run_goto_hook(self, tab: FakeTab, url: str) -> None:
        if self._on_goto is not None:
            await self._on_goto(tab, url)


class FakeLaunchedBrowser:
    """``LaunchedBrowser`` handle returned by ``FakeBrowserLauncher``."""

    def __init__(
        self,
        *,
        launcher: FakeBrowserLauncher,
        request: BrowserLaunchRequest,
        fake_context: FakeBrowserContext,
    ) -> None:
        self._launcher: FakeBrowserLauncher = launcher
        self.browser_id: str = request.browser_id
        self.shared: bool = request.shared
        self.config: BrowserLaunchConfig = request.config
        self.launch_kwargs: dict[str, object] = dict(request.launch_kwargs)
        self.fake_context: FakeBrowserContext = fake_context
        self.closed: bool = False

    @property
    def context(self) -> BrowserContext:
        return cast(BrowserContext, cast(object, self.fake_context))

    @property
    def tabs(self) -> list[FakeTab]:
        return self.fake_context.pages

    def tab_with_url(self, url: str) -> FakeTab:
        for tab in self.fake_context.all_tabs:
            if tab.url == url:
                return tab
        raise LookupError(f"No Tab found with url={url!r} in browser={self.browser_id}")

    async def close(self) -> None:
        await self._launcher.handle_close(self)
        self.closed = True


class FakeBrowserLauncher:
    """In-memory ``BrowserLauncher`` adapter for tests."""

    def __init__(
        self,
        *,
        launch_delays_s: dict[str, float] | None = None,
        on_close: Callable[[FakeLaunchedBrowser], Awaitable[None]] | None = None,
        on_goto: Callable[[FakeTab, str], Awaitable[None]] | None = None,
    ) -> None:
        self._launch_delays_s: dict[str, float] = (
            dict(launch_delays_s) if launch_delays_s is not None else {}
        )
        self._on_close: Callable[[FakeLaunchedBrowser], Awaitable[None]] | None = (
            on_close
        )
        self._on_goto: Callable[[FakeTab, str], Awaitable[None]] | None = on_goto
        self._queued_failures: dict[str, list[Exception]] = {}
        self.launches: list[FakeLaunchedBrowser] = []
        self.launch_counts: dict[str, int] = {}
        self.close_counts: dict[str, int] = {}

    def fail_next_launch(self, browser_id: str, error: Exception | None = None) -> None:
        exc = (
            error
            if error is not None
            else RuntimeError(f"Simulated launch failure for {browser_id}")
        )
        self._queued_failures.setdefault(browser_id, []).append(exc)

    def browsers_for(self, browser_id: str) -> list[FakeLaunchedBrowser]:
        return [b for b in self.launches if b.browser_id == browser_id]

    def last_browser(self, browser_id: str) -> FakeLaunchedBrowser:
        matches = self.browsers_for(browser_id)
        if not matches:
            raise KeyError(f"No launched Browser recorded for {browser_id!r}")
        return matches[-1]

    async def handle_close(self, launched: FakeLaunchedBrowser) -> None:
        if self._on_close is not None:
            await self._on_close(launched)
        self.close_counts[launched.browser_id] = (
            self.close_counts.get(launched.browser_id, 0) + 1
        )

    async def launch(self, request: BrowserLaunchRequest) -> BrowserLaunchResult:
        self.launch_counts[request.browser_id] = (
            self.launch_counts.get(request.browser_id, 0) + 1
        )

        failures = self._queued_failures.get(request.browser_id)
        if failures:
            raise failures.pop(0)

        delay_s = self._launch_delays_s.get(request.browser_id, 0.0)
        if delay_s > 0.0:
            await asyncio.sleep(delay_s)

        fake_context = FakeBrowserContext(on_goto=self._on_goto)
        initial_tab = await fake_context.new_page()
        launched = FakeLaunchedBrowser(
            launcher=self,
            request=request,
            fake_context=fake_context,
        )
        self.launches.append(launched)
        return BrowserLaunchResult(
            browser=launched,
            initial_page=cast(Page, cast(object, initial_tab)),
        )
