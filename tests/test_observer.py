"""Unit tests for PageObserver post-action settle behavior."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import cast

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page, Request

from camoufox_cli.observer import (
    MUTATION_STATE_SYMBOL_KEY,
    PageObserver,
    SettleConfig,
)


class _VirtualClock:
    def __init__(self) -> None:
        self.now: float = 100.0
        self._scheduled: list[tuple[float, Callable[[], None]]] = []

    def monotonic(self) -> float:
        return self.now

    def schedule(self, delay_ms: int, fn: Callable[[], None]) -> None:
        self._scheduled.append((self.now + delay_ms / 1000.0, fn))
        self._scheduled.sort(key=lambda item: item[0])

    def advance(self, ms: float) -> None:
        target = self.now + ms / 1000.0
        while self._scheduled and self._scheduled[0][0] <= target + 1e-9:
            at, fn = self._scheduled.pop(0)
            self.now = max(self.now, at)
            fn()
        self.now = target


class _FakeFrame:
    pass


class _FakeRequest:
    def __init__(
        self,
        resource_type: str = "fetch",
        *,
        navigation: bool = False,
        frame: _FakeFrame | None = None,
    ) -> None:
        self.resource_type: str = resource_type
        self._navigation: bool = navigation
        self.frame: _FakeFrame = frame or _FakeFrame()

    def is_navigation_request(self) -> bool:
        return self._navigation


class _FakePage:
    def __init__(self, clock: _VirtualClock) -> None:
        self.clock: _VirtualClock = clock
        self.url: str = "https://example.com"
        self.main_frame: _FakeFrame = _FakeFrame()
        self.listeners: dict[str, list[Callable[..., None]]] = {}
        self.mutation_count: int = 0
        self.last_mutation_at_ms: float = 0.0
        self.observer_installed: bool = False
        self.load_state_calls: list[str] = []
        self.evaluate_error: PlaywrightError | None = None

    def on(self, event: str, fn: Callable[..., None]) -> None:
        self.listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Callable[..., None]) -> None:
        if event in self.listeners:
            self.listeners[event] = [f for f in self.listeners[event] if f != fn]

    def emit(self, event: str, *args: object) -> None:
        for fn in list(self.listeners.get(event, [])):
            fn(*args)

    async def wait_for_timeout(self, timeout: float) -> None:
        self.clock.advance(timeout)

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: float | None = None
    ) -> None:
        del timeout
        self.load_state_calls.append(state)

    def trigger_mutation(self) -> None:
        self.mutation_count += 1
        self.last_mutation_at_ms = self.clock.now * 1000.0

    async def evaluate(self, js: str, arg: object = None) -> object:
        if self.evaluate_error is not None:
            raise self.evaluate_error
        if arg != MUTATION_STATE_SYMBOL_KEY:
            return None
        if "new MutationObserver" in js:
            self.observer_installed = True
            self.mutation_count = 0
            self.last_mutation_at_ms = 0.0
            return None
        if "delete globalThis" in js:
            self.observer_installed = False
            return None
        if not self.observer_installed:
            return None
        idle_ms = (
            max(0.0, self.clock.now * 1000.0 - self.last_mutation_at_ms)
            if self.last_mutation_at_ms > 0
            else -1.0
        )
        return {"count": self.mutation_count, "idleMs": idle_ms}


def _as_page(fake: _FakePage) -> Page:
    return cast(Page, cast(object, fake))


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _VirtualClock:
    vc = _VirtualClock()
    monkeypatch.setattr(time, "monotonic", vc.monotonic)
    return vc


class TestPageObserver:
    async def test_fast_path_returns_after_detection_window(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
            )
        )
        await observer.arm(_as_page(page))

        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.had_activity is False
        assert result.hit_cap is False
        assert result.elapsed_ms == 250

    async def test_dom_mutation_waits_full_quiet_window(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
            )
        )
        await observer.arm(_as_page(page))

        clock.schedule(100, page.trigger_mutation)
        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.had_activity is True
        assert result.mutation_count == 1
        assert result.hit_cap is False
        assert 1100 <= result.elapsed_ms <= 1200

    async def test_network_request_waits_for_completion_plus_quiet_window(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
            )
        )
        await observer.arm(_as_page(page))

        req = _FakeRequest("fetch")
        req_obj = cast(Request, cast(object, req))
        clock.schedule(50, lambda: page.emit("request", req_obj))
        clock.schedule(500, lambda: page.emit("requestfinished", req_obj))

        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.had_activity is True
        assert result.request_count == 1
        assert result.hit_cap is False
        assert 1500 <= result.elapsed_ms <= 1600

    async def test_untracked_image_request_does_not_delay_return(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
            )
        )
        await observer.arm(_as_page(page))

        img = _FakeRequest("image")
        page.emit("request", cast(Request, cast(object, img)))
        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.had_activity is False
        assert result.request_count == 0
        assert result.elapsed_ms == 250

    async def test_continuous_mutations_stop_at_max_wait_cap(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(detection_ms=250, quiet_ms=1000, max_wait_ms=2000, poll_ms=50)
        )
        await observer.arm(_as_page(page))

        for t in range(50, 2500, 200):
            clock.schedule(t, page.trigger_mutation)

        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.had_activity is True
        assert result.hit_cap is True
        assert result.elapsed_ms == 2000

    async def test_main_frame_navigation_waits_for_domcontentloaded_and_rearms(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        observer = PageObserver(
            SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
            )
        )
        await observer.arm(_as_page(page))

        clock.schedule(
            50,
            lambda: page.emit(
                "framenavigated", cast(Frame, cast(object, page.main_frame))
            ),
        )
        result = await observer.wait_until_settled(_as_page(page))
        await observer.disarm(_as_page(page))

        assert result.navigated is True
        assert page.load_state_calls == ["domcontentloaded"]
        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False
