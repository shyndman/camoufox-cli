"""Unit tests for the unified TabObserver interface."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from typing import cast

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page, Request

from camoufox_cli.observation import (
    SettleConfig,
    TabObserver,
)


class _VirtualClock:
    def __init__(self) -> None:
        self.now_s: float = 100.0
        self._scheduled: list[tuple[float, Callable[[], None]]] = []

    def monotonic(self) -> float:
        return self.now_s

    def schedule(self, delay_ms: int, fn: Callable[[], None]) -> None:
        self._scheduled.append((self.now_s + delay_ms / 1000.0, fn))
        self._scheduled.sort(key=lambda item: item[0])

    def advance(self, ms: float) -> None:
        target_s = self.now_s + ms / 1000.0
        while self._scheduled and self._scheduled[0][0] <= target_s + 1e-9:
            at_s, fn = self._scheduled.pop(0)
            self.now_s = max(self.now_s, at_s)
            fn()
        self.now_s = target_s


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


class _FakeLocator:
    def __init__(self, snapshot_text: str) -> None:
        self._snapshot_text: str = snapshot_text

    async def aria_snapshot(self, *, mode: str = "default") -> str:
        assert mode == "ai"
        return self._snapshot_text


class _FakePage:
    def __init__(
        self,
        clock: _VirtualClock,
        *,
        url: str = "https://example.com",
        body_snapshot: str = '- heading "Default" [ref=e1]',
    ) -> None:
        self.clock: _VirtualClock = clock
        self.url: str = url
        self.body_snapshot: str = body_snapshot
        self.scoped_snapshots: dict[str, str] = {}
        self.globals: dict[str, str] = {}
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

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            return _FakeLocator(self.body_snapshot)
        return _FakeLocator(self.scoped_snapshots[selector])

    async def wait_for_timeout(self, timeout: float) -> None:
        self.clock.advance(timeout)

    async def wait_for_load_state(
        self, state: str = "load", *, timeout: float | None = None
    ) -> None:
        del timeout
        self.load_state_calls.append(state)

    def trigger_mutation(self) -> None:
        self.mutation_count += 1
        self.last_mutation_at_ms = self.clock.now_s * 1000.0

    def navigate(self, new_body_snapshot: str, *, new_url: str | None = None) -> None:
        self.globals.clear()
        self.body_snapshot = new_body_snapshot
        if new_url is not None:
            self.url = new_url

    async def evaluate(self, js: str, arg: object = None) -> object:
        if self.evaluate_error is not None:
            raise self.evaluate_error
        if isinstance(arg, list):
            pair = cast("list[str]", arg)
            key, fresh = pair[0], pair[1]
            if key not in self.globals:
                self.globals[key] = fresh
            return self.globals[key]
        if isinstance(arg, str):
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
                max(0.0, self.clock.now_s * 1000.0 - self.last_mutation_at_ms)
                if self.last_mutation_at_ms > 0
                else -1.0
            )
            return {"count": self.mutation_count, "idleMs": idle_ms}
        return None


def _as_page(fake: _FakePage) -> Page:
    return cast(Page, cast(object, fake))


@pytest.fixture
def clock() -> _VirtualClock:
    return _VirtualClock()


@pytest.fixture
def observer(clock: _VirtualClock) -> Iterator[TabObserver]:
    obs = TabObserver(
        session="unit-test",
        settle_config=SettleConfig(
            detection_ms=250, quiet_ms=1000, max_wait_ms=10_000, poll_ms=50
        ),
        clock=clock.monotonic,
    )
    yield obs
    obs.cleanup()


class TestTabSettling:
    async def test_fast_path_returns_after_detection_window(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _noop() -> str:
            return "ok"

        obs = await observer.observe_action(lambda: _as_page(page), _noop)

        assert obs.value == "ok"
        assert obs.settled is not None
        assert obs.settled.settle.had_activity is False
        assert obs.settled.settle.hit_cap is False
        assert obs.settled.settle.elapsed_ms == 250
        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False

    async def test_dom_mutation_waits_full_quiet_window(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _act() -> None:
            clock.schedule(100, page.trigger_mutation)

        obs = await observer.observe_action(lambda: _as_page(page), _act)

        assert obs.settled is not None
        assert obs.settled.settle.had_activity is True
        assert obs.settled.settle.mutation_count == 1
        assert obs.settled.settle.hit_cap is False
        assert 1100 <= obs.settled.settle.elapsed_ms <= 1200

    async def test_network_request_waits_for_completion_plus_quiet_window(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)
        req = _FakeRequest("fetch")
        req_obj = cast(Request, cast(object, req))

        async def _act() -> None:
            clock.schedule(50, lambda: page.emit("request", req_obj))
            clock.schedule(500, lambda: page.emit("requestfinished", req_obj))

        obs = await observer.observe_action(lambda: _as_page(page), _act)

        assert obs.settled is not None
        assert obs.settled.settle.had_activity is True
        assert obs.settled.settle.request_count == 1
        assert obs.settled.settle.hit_cap is False
        assert 1500 <= obs.settled.settle.elapsed_ms <= 1600

    async def test_untracked_image_request_does_not_delay_return(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)
        img = _FakeRequest("image")

        async def _act() -> None:
            page.emit("request", cast(Request, cast(object, img)))

        obs = await observer.observe_action(lambda: _as_page(page), _act)

        assert obs.settled is not None
        assert obs.settled.settle.had_activity is False
        assert obs.settled.settle.request_count == 0
        assert obs.settled.settle.elapsed_ms == 250

    async def test_continuous_mutations_stop_at_max_wait_cap(
        self, clock: _VirtualClock
    ) -> None:
        page = _FakePage(clock)
        capped = TabObserver(
            session="unit-cap",
            settle_config=SettleConfig(
                detection_ms=250, quiet_ms=1000, max_wait_ms=2000, poll_ms=50
            ),
            clock=clock.monotonic,
        )
        try:

            async def _act() -> None:
                for t_ms in range(50, 2500, 200):
                    clock.schedule(t_ms, page.trigger_mutation)

            obs = await capped.observe_action(lambda: _as_page(page), _act)

            assert obs.settled is not None
            assert obs.settled.settle.had_activity is True
            assert obs.settled.settle.hit_cap is True
            assert obs.settled.settle.elapsed_ms == 2000
        finally:
            capped.cleanup()

    async def test_main_frame_navigation_waits_for_domcontentloaded_and_rearms(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _act() -> None:
            clock.schedule(
                50,
                lambda: page.emit(
                    "framenavigated", cast(Frame, cast(object, page.main_frame))
                ),
            )

        obs = await observer.observe_action(lambda: _as_page(page), _act)

        assert obs.settled is not None
        assert obs.settled.settle.navigated is True
        assert page.load_state_calls == ["domcontentloaded"]
        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False

    async def test_context_reset_error_infers_navigation_and_recovers(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _act() -> None:
            def _reset_once() -> None:
                page.evaluate_error = PlaywrightError(
                    "Execution context was destroyed, "
                    + "most likely because of a navigation"
                )
                page.trigger_mutation()

            clock.schedule(50, _reset_once)

        async def _eval_recovering(js: str, arg: object = None) -> object:
            err = page.evaluate_error
            if err is not None:
                page.evaluate_error = None
                raise err
            return await _FakePage.evaluate(page, js, arg)

        page.evaluate = _eval_recovering  # type: ignore[method-assign]

        obs = await observer.observe_action(lambda: _as_page(page), _act)

        assert obs.settled is not None
        assert obs.settled.settle.navigated is True
        assert page.load_state_calls == ["domcontentloaded"]
        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False


class TestActionObservationLifecycle:
    async def test_handles_initial_tab_creation_during_action(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        active: list[_FakePage] = []

        async def _open() -> str:
            page = _FakePage(
                clock,
                url="https://example.com/start",
                body_snapshot='- heading "Start" [ref=e1]\n- button "Go" [ref=e2]',
            )
            active.append(page)
            return "opened"

        obs = await observer.observe_action(
            lambda: _as_page(active[0]) if active else None,
            _open,
        )

        assert obs.value == "opened"
        assert obs.settled is not None
        assert obs.settled.tab is _as_page(active[0])
        assert obs.settled.url == "https://example.com/start"
        assert obs.settled.tab_changed is True
        assert obs.settled.url_changed is False
        assert obs.settled.snapshot.kind == "full"
        assert observer.resolve_ref("@e2") is not None
        assert all(not fns for fns in active[0].listeners.values())
        assert active[0].observer_installed is False

    async def test_tab_switch_disarms_previous_tab_and_returns_full_snapshot(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        p1 = _FakePage(
            clock,
            url="https://one.test",
            body_snapshot='- button "One" [ref=e1]',
        )
        p2 = _FakePage(
            clock,
            url="https://two.test",
            body_snapshot='- button "Two" [ref=e1]',
        )
        active = p1

        _ = await observer.observe_action(
            lambda: _as_page(active),
            lambda: _return_none(),
        )

        async def _switch() -> None:
            nonlocal active
            active = p2

        obs = await observer.observe_action(lambda: _as_page(active), _switch)

        assert obs.settled is not None
        assert obs.settled.tab is _as_page(p2)
        assert obs.settled.tab_changed is True
        assert obs.settled.url_changed is False
        assert obs.settled.snapshot.kind == "full"
        assert obs.settled.snapshot.content == p2.body_snapshot
        assert all(not fns for fns in p1.listeners.values())
        assert all(not fns for fns in p2.listeners.values())
        assert p1.observer_installed is False
        assert p2.observer_installed is False

    async def test_same_tab_url_change_reports_url_changed(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(
            clock,
            url="https://spa.test/#/home",
            body_snapshot='- link "Settings" [ref=e1]',
        )
        _ = await observer.observe_action(lambda: _as_page(page), _return_none)

        async def _click_spa() -> None:
            def _delayed_route() -> None:
                page.url = "https://spa.test/#/settings"
                page.body_snapshot = '- heading "Settings" [ref=e1]'
                page.trigger_mutation()

            clock.schedule(100, _delayed_route)

        obs = await observer.observe_action(lambda: _as_page(page), _click_spa)

        assert obs.settled is not None
        assert obs.settled.tab_changed is False
        assert obs.settled.url_changed is True
        assert obs.settled.url == "https://spa.test/#/settings"

    async def test_skips_settle_and_disarms_when_should_observe_is_false(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _fail() -> bool:
            return False

        obs = await observer.observe_action(
            lambda: _as_page(page),
            _fail,
            should_observe=lambda ok: ok,
        )

        assert obs.value is False
        assert obs.settled is None
        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False

    async def test_disarms_when_action_raises(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock)

        async def _boom() -> None:
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            _ = await observer.observe_action(lambda: _as_page(page), _boom)

        assert all(not fns for fns in page.listeners.values())
        assert page.observer_installed is False


class TestSnapshotsAndDiffing:
    async def test_no_baseline_returns_full_and_writes_temp_file(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(
            clock, body_snapshot='- heading "One" [ref=e1]\n- button "Go" [ref=e2]'
        )
        obs = await observer.observe_action(lambda: _as_page(page), _return_none)

        assert obs.settled is not None
        outcome = obs.settled.snapshot
        assert outcome.kind == "full"
        assert outcome.content == page.body_snapshot
        assert os.path.exists(outcome.file_path)
        with open(outcome.file_path, encoding="utf-8") as f:
            assert f.read() == page.body_snapshot

    async def test_same_doc_with_shared_refs_returns_compact_diff(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        initial = (
            "- generic [ref=e1]:\n"
            '  - button "Accept All" [ref=e2]\n'
            '  - heading "Main" [ref=e3]'
        )
        page = _FakePage(clock, body_snapshot=initial)
        _ = await observer.observe_action(lambda: _as_page(page), _return_none)

        async def _dismiss() -> None:
            page.body_snapshot = '- generic [ref=e1]:\n  - heading "Main" [ref=e3]'

        obs = await observer.observe_action(lambda: _as_page(page), _dismiss)

        assert obs.settled is not None
        outcome = obs.settled.snapshot
        assert outcome.kind == "diff"
        assert outcome.content is not None
        assert not outcome.content.startswith("---")
        assert "@@" in outcome.content
        assert '-  - button "Accept All" [ref=e2]' in outcome.content
        assert os.path.exists(outcome.file_path)
        with open(outcome.file_path, encoding="utf-8") as f:
            assert f.read() == page.body_snapshot

    async def test_same_doc_unchanged_reuses_file_path(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        snap = '- heading "Static" [ref=e1]\n- button "Noop" [ref=e2]'
        page = _FakePage(clock, body_snapshot=snap)
        first = await observer.observe_action(lambda: _as_page(page), _return_none)
        second = await observer.observe_action(lambda: _as_page(page), _return_none)

        assert first.settled is not None and second.settled is not None
        assert second.settled.snapshot.kind == "unchanged"
        assert second.settled.snapshot.content is None
        assert second.settled.snapshot.file_path == first.settled.snapshot.file_path

    async def test_navigation_returns_full_even_when_ref_strings_collide(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(
            clock, body_snapshot='- heading "Page 1" [ref=e1]\n- link "Next" [ref=e2]'
        )
        _ = await observer.observe_action(lambda: _as_page(page), _return_none)

        async def _nav() -> None:
            # New document resets Playwright's ref counter back to e1, e2.
            page.navigate('- heading "Page 2" [ref=e1]\n- button "Save" [ref=e2]')

        obs = await observer.observe_action(lambda: _as_page(page), _nav)

        assert obs.settled is not None
        assert obs.settled.snapshot.kind == "full"
        assert obs.settled.snapshot.content == page.body_snapshot
        save = observer.resolve_ref("@e2")
        assert save is not None and save.role == "button" and save.name == "Save"

    async def test_same_doc_with_zero_shared_refs_returns_full(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock, body_snapshot='- heading "Old" [ref=e1]')
        _ = await observer.observe_action(lambda: _as_page(page), _return_none)

        async def _replace() -> None:
            page.body_snapshot = '- heading "New" [ref=e9]'

        obs = await observer.observe_action(lambda: _as_page(page), _replace)

        assert obs.settled is not None
        assert obs.settled.snapshot.kind == "full"
        assert obs.settled.snapshot.content == page.body_snapshot

    async def test_explicit_capture_always_returns_full_and_supports_interactive(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        full = (
            "- generic [active] [ref=e1]:\n"
            '  - heading "Title" [level=1] [ref=e2]\n'
            '  - link "Click" [ref=e3] [cursor=pointer]:\n'
            "    - /url: https://example.com\n"
            "  - text: hello\n"
            '  - button "OK" [ref=e8]'
        )
        page = _FakePage(clock, body_snapshot=full)

        first = await observer.capture_snapshot(_as_page(page))
        second = await observer.capture_snapshot(_as_page(page), interactive=True)

        assert first.kind == "full"
        assert first.content == full
        assert second.kind == "full"
        assert second.content == (
            '  - link "Click" [ref=e3] [cursor=pointer]:\n  - button "OK" [ref=e8]'
        )
        assert second.file_path == first.file_path

    async def test_explicit_scoped_updates_refs_without_clobbering_body_baseline(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        full = '- heading "Title" [ref=e1]\n- button "Click" [ref=e2]'
        page = _FakePage(clock, body_snapshot=full)
        page.scoped_snapshots["form"] = '- textbox "Email" [ref=e5]'

        _ = await observer.capture_snapshot(_as_page(page))
        scoped = await observer.capture_snapshot(_as_page(page), selector="form")

        assert scoped.content == '- textbox "Email" [ref=e5]'
        scoped_ref = observer.resolve_ref("@e5")
        assert scoped_ref is not None and scoped_ref.role == "textbox"
        assert observer.resolve_ref("@e1") is None

        # Next action still diffs against the original body baseline.
        after = await observer.observe_action(lambda: _as_page(page), _return_none)
        assert after.settled is not None
        assert after.settled.snapshot.kind == "unchanged"
        assert observer.resolve_ref("@e1") is not None

    async def test_cleanup_removes_temp_directory_and_clears_state(
        self, clock: _VirtualClock
    ) -> None:
        obs = TabObserver(session="unit-cleanup", clock=clock.monotonic)
        page = _FakePage(clock, body_snapshot='- heading "Hi" [ref=e1]')
        outcome = await obs.capture_snapshot(_as_page(page))
        snap_dir = os.path.dirname(outcome.file_path)

        assert os.path.isdir(snap_dir)
        assert obs.resolve_ref("@e1") is not None

        obs.cleanup()

        assert not os.path.exists(snap_dir)
        assert obs.resolve_ref("@e1") is None


class TestRefIndexingAndResolution:
    async def test_indexes_roles_names_nth_and_ignores_non_ref_lines(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        aria = (
            "- generic [active] [ref=e1]:\n"
            '  - heading "Home" [level=1] [ref=e2]\n'
            "  - text: plain label\n"
            "  - /url: https://example.com\n"
            '  - option "Red" [selected]\n'
            '  - link "Home" [ref=e3] [cursor=pointer]:\n'
            '  - link "Home" [ref=e5]\n'
            r'  - button "Say \"Hi\" [ref=e99]" [ref=e8]'
        )
        page = _FakePage(clock, body_snapshot=aria)

        _ = await observer.capture_snapshot(_as_page(page))

        e1 = observer.resolve_ref("e1")
        assert e1 is not None and e1.role == "generic" and e1.name == ""

        e2 = observer.resolve_ref("@e2")
        assert e2 is not None and e2.role == "heading" and e2.name == "Home"

        e3 = observer.resolve_ref("@e3")
        e5 = observer.resolve_ref("e5")
        assert e3 is not None and e5 is not None
        assert e3.nth == 0 and e5.nth == 1
        assert e3.role == e5.role == "link"

        e8 = observer.resolve_ref("@e8")
        assert e8 is not None and e8.role == "button"
        assert observer.resolve_ref("@e99") is None
        assert observer.resolve_ref("e999") is None

    async def test_next_snapshot_replaces_previous_refs_and_empty_clears(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock, body_snapshot='- link "A" [ref=e1]')
        _ = await observer.capture_snapshot(_as_page(page))
        assert observer.resolve_ref("@e1") is not None

        page.body_snapshot = '- button "B" [ref=e2]'
        _ = await observer.capture_snapshot(_as_page(page))
        assert observer.resolve_ref("@e1") is None
        b = observer.resolve_ref("@e2")
        assert b is not None and b.role == "button"

        page.body_snapshot = ""
        _ = await observer.capture_snapshot(_as_page(page))
        assert observer.resolve_ref("@e2") is None

    async def test_clear_refs_drops_refs_without_deleting_temp_dir(
        self, clock: _VirtualClock, observer: TabObserver
    ) -> None:
        page = _FakePage(clock, body_snapshot='- button "Go" [ref=e1]')
        outcome = await observer.capture_snapshot(_as_page(page))

        observer.clear_refs()

        assert observer.resolve_ref("@e1") is None
        assert os.path.exists(outcome.file_path)


async def _return_none() -> None:
    return None
