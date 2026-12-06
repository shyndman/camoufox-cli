"""Tests for BrowserRuntime and Session Tab bookkeeping without launching a browser."""

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, cast, override

import pytest
from playwright.async_api import BrowserContext, Page
from pydantic import ValidationError

import camoufox_cli.browser as browser_mod
from camoufox_cli.browser import PROFILE_LOCK_FILES, BrowserRuntime
from camoufox_cli.launch_config import (
    FLAG_CLONE_FROM,
    FLAG_HEADED,
    FLAG_LOCALE,
    FLAG_NO_GEOIP,
    FLAG_PERSISTENT,
    FLAG_PROXY,
    BrowserLaunchConfig,
    LaunchConfigConflictError,
)
from camoufox_cli.session import _MAX_HISTORY, Session
from camoufox_cli.types import ProxySettings


class _FakeAriaLocator:
    def __init__(self, snapshot_text: str) -> None:
        self._snapshot_text: str = snapshot_text

    async def aria_snapshot(self, *, mode: str = "default") -> str:
        assert mode == "ai"
        return self._snapshot_text


class FakePage:
    def __init__(
        self,
        url: str,
        title: str = "Title",
        *,
        context: "FakeContext | None" = None,
        snapshot: str = '- button "Go" [ref=e1]',
    ) -> None:
        self.url: str = url
        self._title: str = title
        self._context: FakeContext | None = context
        self.snapshot: str = snapshot
        self.closed: bool = False
        self.brought_to_front: int = 0
        self._listeners: dict[str, list[Callable[[Page], object]]] = {}

    def on(self, event: str, fn: Callable[[Page], object]) -> None:
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Callable[[Page], object]) -> None:
        listeners = self._listeners.get(event)
        if listeners and fn in listeners:
            listeners.remove(fn)

    def emit_popup(self, popup: "FakePage") -> None:
        if self._context is not None and popup not in self._context._pages:
            self._context._pages.append(popup)
        for fn in list(self._listeners.get("popup", [])):
            _ = fn(cast(Page, cast(object, popup)))

    def emit_close(self) -> None:
        self.closed = True
        if self._context is not None and self in self._context._pages:
            self._context._pages.remove(self)
        for fn in list(self._listeners.get("close", [])):
            _ = fn(cast(Page, cast(object, self)))

    def locator(self, selector: str) -> _FakeAriaLocator:
        del selector
        return _FakeAriaLocator(self.snapshot)

    async def evaluate(self, js: str, arg: object = None) -> object:
        del js
        if isinstance(arg, list):
            return "doc-fake"
        return None

    async def title(self) -> str:
        return self._title

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def close(self) -> None:
        self.emit_close()


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self._pages: list[FakePage] = pages

    @property
    def pages(self) -> list[FakePage]:
        return self._pages


class _StubLaunchedBrowser:
    def __init__(self, context: BrowserContext) -> None:
        self._context: BrowserContext = context

    @property
    def context(self) -> BrowserContext:
        return self._context

    async def close(self) -> None:
        pass


def _session_with_pages(
    pages: list[FakePage],
    owned: list[FakePage],
    active: FakePage,
    *,
    name: str = "s1",
    share: str | None = None,
) -> Session:
    runtime = BrowserRuntime(browser_id=share or name, shared=share is not None)
    # Duck-typed fakes stand in for the real Playwright objects; cast through
    # object since the fakes only implement the slice of API these tests touch.
    runtime._launched = _StubLaunchedBrowser(
        cast(BrowserContext, cast(object, FakeContext(pages)))
    )
    session = Session(name=name, browser=runtime, share=share)
    for page in owned:
        _ = session._attach_tab(cast(Page, cast(object, page)))
    session._active_tab = cast(Page, cast(object, active))
    return session


class TestCloseCurrentTab:
    async def test_normal_close_switches_to_neighbor_and_resets_refs_history(
        self,
    ) -> None:
        a, b, c = FakePage("https://a"), FakePage("https://b"), FakePage("https://c")
        session = _session_with_pages([a, b, c], [a, b, c], c)
        try:
            _ = await session.capture_snapshot()
            assert session.resolve_ref("@e1") is not None
            session.push_history("https://c")
            session.push_history("https://c2")

            has_survivor = await session.close_current_tab()

            assert has_survivor is True
            assert c.closed is True
            assert session.get_page() is b
            assert session.resolve_ref("@e1") is None
            assert session._history == ["https://b"]
            assert session._history_index == 0
        finally:
            session.clear_local_state()

    async def test_external_close_recovers_without_crash(self) -> None:
        """Active tab closed externally is not in ctx.pages; promote a survivor."""
        a, b = FakePage("https://a"), FakePage("https://b")
        gone = FakePage("https://gone")
        session = _session_with_pages([a, b], [a, b, gone], gone)

        has_survivor = await session.close_current_tab()

        assert has_survivor is True
        assert session.get_page() in (a, b)
        # The tab is already gone; we must not call close() on it.
        assert gone.closed is False

    async def test_closing_last_tab_closes_tab_clears_state_and_returns_false(
        self,
    ) -> None:
        only = FakePage("https://only")
        session = _session_with_pages([only], [only], only)
        _ = await session.capture_snapshot()
        assert session.resolve_ref("@e1") is not None
        session.push_history("https://only")

        has_survivor = await session.close_current_tab()

        assert has_survivor is False
        assert only.closed is True
        assert session.has_tabs is False
        assert session.resolve_ref("@e1") is None
        assert session._history == []
        with pytest.raises(RuntimeError, match="no open Tab"):
            _ = session.get_page()


class _RecordingContext:
    def __init__(self) -> None:
        self.extra_headers_calls: list[dict[str, str]] = []
        self.pages: list[_LaunchPage] = []

    def set_extra_http_headers(self, headers: dict[str, str]) -> None:
        self.extra_headers_calls.append(headers)

    async def new_page(self) -> "_LaunchPage":
        page = _LaunchPage(self, url=f"about:blank#{len(self.pages)}")
        self.pages.append(page)
        return page


class _LaunchPage:
    def __init__(self, context: _RecordingContext, url: str = "about:blank") -> None:
        self.context: _RecordingContext = context
        self.url: str = url
        self.brought_to_front: int = 0

    def on(self, event: str, fn: object) -> None:
        del event, fn

    def remove_listener(self, event: str, fn: object) -> None:
        del event, fn

    async def title(self) -> str:
        return "Fake"

    async def bring_to_front(self) -> None:
        self.brought_to_front += 1

    async def close(self) -> None:
        if self in self.context.pages:
            self.context.pages.remove(self)


class _LaunchBrowser:
    def __init__(self, context: _RecordingContext) -> None:
        self._context: _RecordingContext = context
        self.new_context_calls: int = 0
        self.direct_new_page_calls: int = 0

    async def new_context(self) -> _RecordingContext:
        self.new_context_calls += 1
        return self._context

    async def new_page(self) -> _LaunchPage:
        self.direct_new_page_calls += 1
        return await self._context.new_page()


class _FakeAsyncCamoufox:
    """Stand-in for camoufox.async_api.AsyncCamoufox capturing launch kwargs."""

    last_kwargs: "dict[str, object] | None" = None
    last_browser: _LaunchBrowser | None = None
    enter_calls: int = 0

    def __init__(self, **kwargs: object) -> None:
        type(self).last_kwargs = kwargs
        self._context: _RecordingContext = _RecordingContext()
        self._browser: _LaunchBrowser = _LaunchBrowser(self._context)

    async def __aenter__(self) -> _LaunchBrowser:
        type(self).enter_calls += 1
        type(self).last_browser = self._browser
        return self._browser

    async def __aexit__(self, *exc: object) -> bool:
        return False


class TestBrowserRuntimeAndSessionTabs:
    async def test_first_open_creates_explicit_context_with_no_phantom_tab(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)
        _FakeAsyncCamoufox.enter_calls = 0
        _FakeAsyncCamoufox.last_browser = None

        runtime = BrowserRuntime(browser_id="pool", shared=True)
        tab1 = await runtime.open_initial_or_new_tab(BrowserLaunchConfig(headless=True))
        assert _FakeAsyncCamoufox.enter_calls == 1
        assert _FakeAsyncCamoufox.last_browser is not None
        assert _FakeAsyncCamoufox.last_browser.new_context_calls == 1
        assert _FakeAsyncCamoufox.last_browser.direct_new_page_calls == 0

        ctx = cast(_RecordingContext, cast(object, runtime.get_context()))
        assert len(ctx.pages) == 1
        assert ctx.pages[0] is tab1

        tab2 = await runtime.open_initial_or_new_tab(BrowserLaunchConfig(headless=True))
        assert _FakeAsyncCamoufox.enter_calls == 1
        assert len(ctx.pages) == 2
        assert tab2 is not tab1
        await runtime.close()

    async def test_session_tab_isolation_and_switch_resets_refs_history(
        self,
    ) -> None:
        p1 = FakePage("https://one", "One")
        p2 = FakePage("https://two", "Two")
        other = FakePage("https://other", "Other")
        all_pages = [p1, other, p2]

        s1 = _session_with_pages(all_pages, [p1, p2], p1, name="w1", share="pool")
        s2 = Session(name="w2", browser=s1.browser, share="pool")
        _ = s2._attach_tab(cast(Page, cast(object, other)))
        s2._active_tab = cast(Page, cast(object, other))

        try:
            tabs1 = await s1.get_tabs()
            tabs2 = await s2.get_tabs()
            assert [t["url"] for t in tabs1] == ["https://one", "https://two"]
            assert [t["url"] for t in tabs2] == ["https://other"]

            _ = await s1.capture_snapshot()
            s1.push_history("https://one")
            s1.push_history("https://one/sub")

            # Switching to already-active tab keeps refs/history intact.
            _ = await s1.switch_to_tab(0)
            assert s1.resolve_ref("@e1") is not None
            assert s1._history == ["https://one", "https://one/sub"]

            # Switching to a different owned tab clears refs and resets history.
            _ = await s1.switch_to_tab(1)
            assert s1.get_page() is p2
            assert p2.brought_to_front == 1
            assert s1.resolve_ref("@e1") is None
            assert s1._history == ["https://two"]

            with pytest.raises(IndexError, match="out of range"):
                _ = await s2.switch_to_tab(1)
        finally:
            s1.clear_local_state()
            s2.clear_local_state()


class TestProxyCredentialScoping:
    """Regression for issue #1: an authenticated proxy must NOT install a
    context-wide Proxy-Authorization header (which Playwright broadcasts to
    every origin). Native proxy auth via the launch kwarg handles the CONNECT
    tunnel instead."""

    async def _launch(self, monkeypatch: pytest.MonkeyPatch) -> BrowserRuntime:
        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)
        _FakeAsyncCamoufox.last_kwargs = None
        runtime = BrowserRuntime(
            proxy="http://user:secretpass@proxy.example:8899", geoip=False
        )
        _ = await runtime.open_initial_or_new_tab(BrowserLaunchConfig(headless=True))
        return runtime

    async def test_no_proxy_authorization_header_is_broadcast(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = await self._launch(monkeypatch)
        # The fake camoufox wires a _RecordingContext in as the page context.
        context = cast(_RecordingContext, cast(object, runtime.get_context()))
        assert context.extra_headers_calls == []

    async def test_credentials_passed_to_native_proxy_auth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ = await self._launch(monkeypatch)
        kwargs = _FakeAsyncCamoufox.last_kwargs
        assert kwargs is not None
        proxy = cast(ProxySettings, kwargs["proxy"])
        assert proxy.get("username") == "user"
        assert proxy.get("password") == "secretpass"
        assert proxy["server"] == "http://proxy.example:8899"


class TestLaunchConfigCloneAndRollback:
    async def test_clone_from_copies_profile_skips_locks_and_cleans_up(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = tmp_path / "source"
        src.mkdir()
        _ = (src / "cookies.sqlite").write_text("marker")
        for lock_name in PROFILE_LOCK_FILES:
            _ = (src / lock_name).write_text("locked")
        os.symlink("127.0.0.1:+999", src / "dangling-lock")

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)
        _FakeAsyncCamoufox.last_kwargs = None

        runtime = BrowserRuntime(browser_id="work")
        cfg = BrowserLaunchConfig(headless=True, clone_from=str(src), locale="fr-FR")
        _ = await runtime.open_initial_or_new_tab(config=cfg)

        assert runtime.is_running is True
        assert runtime.launch_config == cfg
        eph = runtime._ephemeral_dir
        assert eph is not None
        assert (Path(eph) / "cookies.sqlite").read_text() == "marker"
        for lock_name in PROFILE_LOCK_FILES:
            assert not (Path(eph) / lock_name).exists()

        kwargs = _FakeAsyncCamoufox.last_kwargs
        assert kwargs is not None
        assert kwargs["user_data_dir"] == eph
        assert kwargs["persistent_context"] is True

        await runtime.close()
        assert not os.path.exists(eph)
        assert runtime._ephemeral_dir is None
        assert runtime.is_running is False

    async def test_launch_rollback_on_enter_failure_allows_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = tmp_path / "source"
        src.mkdir()
        _ = (src / "data.txt").write_text("ok")

        attempts = 0

        class _FlakyCamoufox(_FakeAsyncCamoufox):
            @override
            async def __aenter__(self) -> _LaunchBrowser:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("boom on enter")
                return await super().__aenter__()

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FlakyCamoufox)

        runtime = BrowserRuntime(browser_id="retry")
        cfg = BrowserLaunchConfig(headless=True, clone_from=str(src))
        with pytest.raises(RuntimeError, match="boom on enter"):
            _ = await runtime.open_initial_or_new_tab(config=cfg)

        assert runtime.is_running is False
        assert runtime.launch_config is None
        assert runtime._ephemeral_dir is None

        _ = await runtime.open_initial_or_new_tab(config=cfg)
        assert runtime.is_running is True
        assert runtime._ephemeral_dir is not None
        eph = runtime._ephemeral_dir
        await runtime.close()
        assert not os.path.exists(eph)

    async def test_launch_rollback_calls_aexit_when_new_page_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aexit_calls = 0

        class _BrokenContext:
            async def new_page(self) -> _LaunchPage:
                raise RuntimeError("new_page failed")

        class _BrokenBrowser:
            async def new_context(self) -> _BrokenContext:
                return _BrokenContext()

        class _FailNewPageCamoufox:
            def __init__(self, **kwargs: object) -> None:
                del kwargs

            async def __aenter__(self) -> _BrokenBrowser:
                return _BrokenBrowser()

            async def __aexit__(self, *exc: object) -> bool:
                nonlocal aexit_calls
                aexit_calls += 1
                return False

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FailNewPageCamoufox)

        runtime = BrowserRuntime(browser_id="s1")
        with pytest.raises(RuntimeError, match="new_page failed"):
            _ = await runtime.open_initial_or_new_tab(
                config=BrowserLaunchConfig(headless=True)
            )

        assert aexit_calls == 1
        assert runtime.is_running is False
        assert runtime._launched is None
        assert runtime.launch_config is None

    async def test_concurrent_launch_serialized_by_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_calls = 0

        class _SlowCamoufox(_FakeAsyncCamoufox):
            @override
            async def __aenter__(self) -> _LaunchBrowser:
                nonlocal enter_calls
                enter_calls += 1
                await asyncio.sleep(0.05)
                return await super().__aenter__()

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _SlowCamoufox)

        runtime = BrowserRuntime(browser_id="concurrent")
        cfg = BrowserLaunchConfig(headless=True)
        pages = await asyncio.gather(
            runtime.open_initial_or_new_tab(config=cfg),
            runtime.open_initial_or_new_tab(config=cfg),
        )
        assert enter_calls == 1
        assert len(pages) == 2
        assert pages[0] is not pages[1]
        await runtime.close()


class TestSessionHistoryAndTabSignature:
    def test_push_history_warns_and_truncates_past_limit(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        session = Session(name="hist")
        with caplog.at_level(logging.WARNING, logger="camoufox_cli.session"):
            for i in range(_MAX_HISTORY + 3):
                session.push_history(f"https://example.com/{i}")

        assert len(session._history) == _MAX_HISTORY
        assert session._history[0] == "https://example.com/3"
        assert session._history[-1] == f"https://example.com/{_MAX_HISTORY + 2}"
        assert "exceeded" in caplog.text

    async def test_clear_local_state_resets_history_and_tab_signature(self) -> None:
        p1 = FakePage("https://one", "One")
        session = _session_with_pages([p1], [p1], p1)
        session.push_history("https://one")

        tabs = await session.tabs_if_changed()
        assert tabs is not None
        assert await session.tabs_if_changed() is None

        session.clear_local_state()
        assert session._history == []
        assert session._history_index == -1
        assert session._last_tab_sig is None


class _SharedSessionPair(NamedTuple):
    ctx: FakeContext
    s1: Session
    p1: FakePage
    s2: Session
    p2: FakePage


def _make_shared_session_pair(
    monkeypatch: pytest.MonkeyPatch,
    *,
    on_last_tab_closed: Callable[[Session], None] | None = None,
) -> _SharedSessionPair:
    """Create two Tenant Sessions on one Shared Browser wired via ``ensure_tab``."""
    ctx = FakeContext([])
    runtime = BrowserRuntime(browser_id="pool", shared=True)
    runtime._launched = _StubLaunchedBrowser(cast(BrowserContext, cast(object, ctx)))

    p1 = FakePage("https://w1.test", "W1", context=ctx)
    p2 = FakePage("https://w2.test", "W2", context=ctx)
    queued = [p1, p2]

    async def _fake_open(
        config: BrowserLaunchConfig | None = None,
        *,
        session_name: str | None = None,
    ) -> Page:
        del config, session_name
        page = queued.pop(0)
        ctx._pages.append(page)
        return cast(Page, cast(object, page))

    monkeypatch.setattr(runtime, "open_initial_or_new_tab", _fake_open)

    s1 = Session(
        name="w1",
        browser=runtime,
        share="pool",
        on_last_tab_closed=on_last_tab_closed,
    )
    s2 = Session(
        name="w2",
        browser=runtime,
        share="pool",
        on_last_tab_closed=on_last_tab_closed,
    )
    return _SharedSessionPair(ctx=ctx, s1=s1, p1=p1, s2=s2, p2=p2)


class TestPopupAttributionAndExternalClose:
    async def test_nested_popups_attributed_exclusively_and_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        pair = _make_shared_session_pair(monkeypatch)
        _ = await pair.s1.ensure_tab()
        _ = await pair.s2.ensure_tab()

        # Baseline signatures for both Sessions before popups.
        assert await pair.s1.tabs_if_changed() is not None
        assert await pair.s2.tabs_if_changed() is not None

        pop1 = FakePage("https://pop1.test", "Pop1", context=pair.ctx)
        pop2 = FakePage("https://pop2.test", "Pop2", context=pair.ctx)

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            pair.p1.emit_popup(pop1)
            pop1.emit_popup(pop2)

        assert [t["url"] for t in await pair.s1.get_tabs()] == [
            "https://w1.test",
            "https://pop1.test",
            "https://pop2.test",
        ]
        assert [t["url"] for t in await pair.s2.get_tabs()] == ["https://w2.test"]
        assert await pair.s2.tabs_if_changed() is None
        assert await pair.s1.tabs_if_changed() is not None
        with pytest.raises(IndexError, match="out of range"):
            _ = await pair.s2.switch_to_tab(1)

        assert "Attributed popup Tab (https://pop1.test)" in caplog.text
        assert "Attributed popup Tab (https://pop2.test)" in caplog.text
        assert "session=w1 browser=pool" in caplog.text

    async def test_external_close_non_active_preserves_active_refs_and_history(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        pair = _make_shared_session_pair(monkeypatch)
        try:
            _ = await pair.s1.ensure_tab()
            pop1 = FakePage("https://pop1.test", "Pop1", context=pair.ctx)
            pair.p1.emit_popup(pop1)

            _ = await pair.s1.capture_snapshot()
            pair.s1.push_history("https://w1.test")
            pair.s1.push_history("https://w1.test/next")

            with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
                pop1.emit_close()

            assert [p.url for p in pair.s1.live_tabs()] == ["https://w1.test"]
            assert pair.s1.get_page() is cast(Page, cast(object, pair.p1))
            assert pair.s1.resolve_ref("@e1") is not None
            assert pair.s1._history == ["https://w1.test", "https://w1.test/next"]
            assert "Non-active Tab (https://pop1.test) closed externally" in caplog.text
            assert "session=w1 browser=pool" in caplog.text
        finally:
            pair.s1.clear_local_state()

    async def test_external_close_active_tab_promotes_neighbor_both_ends(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        pair = _make_shared_session_pair(monkeypatch)
        try:
            _ = await pair.s1.ensure_tab()
            pop1 = FakePage("https://pop1.test", "Pop1", context=pair.ctx)
            pop2 = FakePage("https://pop2.test", "Pop2", context=pair.ctx)
            pair.p1.emit_popup(pop1)
            pop1.emit_popup(pop2)

            # Close active index 2 -> promotes index 1 (pop1).
            _ = await pair.s1.switch_to_tab(2)
            _ = await pair.s1.capture_snapshot()
            assert pair.s1.resolve_ref("@e1") is not None
            pair.s1.push_history("https://pop2.test/sub")
            with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
                pop2.emit_close()

            assert pair.s1.get_page() is cast(Page, cast(object, pop1))
            assert pair.s1.resolve_ref("@e1") is None
            assert pair.s1._history == ["https://pop1.test"]
            assert "Active Tab (https://pop2.test) closed externally" in caplog.text
            assert "session=w1 browser=pool" in caplog.text

            # Close active index 0 after switching to index 0 -> promotes remaining tab.
            _ = await pair.s1.switch_to_tab(0)
            pair.p1.emit_close()
            assert pair.s1.get_page() is cast(Page, cast(object, pop1))
            assert [p.url for p in pair.s1.live_tabs()] == ["https://pop1.test"]
        finally:
            pair.s1.clear_local_state()

    async def test_external_close_last_tab_clears_state_and_invokes_callback(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        closed: list[Session] = []
        pair = _make_shared_session_pair(monkeypatch, on_last_tab_closed=closed.append)
        _ = await pair.s1.ensure_tab()
        _ = await pair.s1.capture_snapshot()
        assert pair.s1.resolve_ref("@e1") is not None
        pair.s1.push_history("https://w1.test")
        _ = await pair.s1.tabs_if_changed()

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            pair.p1.emit_close()

        assert closed == [pair.s1]
        assert pair.s1.has_tabs is False
        assert pair.s1._tabs == []
        assert not any(pair.p1._listeners.values())
        assert pair.s1.resolve_ref("@e1") is None
        assert pair.s1._history == []
        assert pair.s1._last_tab_sig is None
        assert "Last Tab (https://w1.test) closed externally" in caplog.text
        assert "session=w1 browser=pool" in caplog.text

    async def test_programmatic_closes_detach_listeners(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        closed: list[Session] = []
        pair = _make_shared_session_pair(monkeypatch, on_last_tab_closed=closed.append)
        _ = await pair.s1.ensure_tab()
        _ = await pair.s2.ensure_tab()
        pop1 = FakePage("https://pop1.test", "Pop1", context=pair.ctx)
        pair.p1.emit_popup(pop1)

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            # Programmatic close-tab on non-last and last Tab.
            assert await pair.s1.close_current_tab() is True
            assert await pair.s1.close_current_tab() is False
            # Programmatic close_tabs on s2.
            await pair.s2.close_tabs()

        assert closed == []
        assert pair.s1._tabs == []
        assert pair.s2._tabs == []
        assert not any(pair.p1._listeners.values())
        assert not any(pop1._listeners.values())
        assert not any(pair.p2._listeners.values())
        assert "closed externally" not in caplog.text

    async def test_duplicate_events_and_popup_after_clear_are_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pair = _make_shared_session_pair(monkeypatch)
        _ = await pair.s1.ensure_tab()
        pop1 = FakePage("https://pop1.test", "Pop1", context=pair.ctx)

        pair.p1.emit_popup(pop1)
        pair.p1.emit_popup(pop1)
        assert len(pair.s1.live_tabs()) == 2

        pop1.emit_close()
        pop1.emit_close()
        assert len(pair.s1.live_tabs()) == 1

        pair.s1.clear_local_state()
        pop_late = FakePage("https://late.test", "Late", context=pair.ctx)
        pair.p1.emit_popup(pop_late)
        assert pair.s1.live_tabs() == []


class TestLaunchFlagValidation:
    def test_from_optional_tracks_explicit_fields_via_model_fields_set(self) -> None:
        empty = BrowserLaunchConfig.from_optional()
        assert empty.has_explicit_values is False
        assert empty.model_fields_set == set()

        explicit_defaults = BrowserLaunchConfig.from_optional(headless=True, geoip=True)
        assert explicit_defaults.has_explicit_values is True
        assert explicit_defaults.model_fields_set == {"headless", "geoip"}

    def test_launch_config_resolve_merges_defaults_and_explicit_values(self) -> None:
        defaults = BrowserLaunchConfig(
            headless=True,
            persistent="/tmp/base",
            proxy="http://127.0.0.1:8080",
            geoip=True,
            locale="en-US",
            clone_from=None,
        )
        assert BrowserLaunchConfig.from_optional().resolve(defaults) == defaults

        overridden = BrowserLaunchConfig.from_optional(
            headless=False, geoip=False, locale="fr-FR"
        ).resolve(defaults)
        assert overridden == BrowserLaunchConfig(
            headless=False,
            persistent="/tmp/base",
            proxy="http://127.0.0.1:8080",
            geoip=False,
            locale="fr-FR",
            clone_from=None,
        )

    @pytest.mark.parametrize(
        ("active", "incoming", "expected_conflicts"),
        [
            # Omitted flags never conflict with any active config.
            (
                BrowserLaunchConfig(
                    headless=False,
                    persistent="/tmp/prof",
                    proxy="http://127.0.0.1:8080",
                    geoip=False,
                    locale="fr-FR",
                ),
                BrowserLaunchConfig.from_optional(),
                [],
            ),
            # Matching explicit flags succeed.
            (
                BrowserLaunchConfig(
                    headless=False,
                    persistent="/tmp/prof",
                    proxy="http://127.0.0.1:8080",
                    geoip=False,
                    locale="fr-FR",
                ),
                BrowserLaunchConfig(
                    headless=False,
                    persistent="/tmp/prof",
                    proxy="http://127.0.0.1:8080",
                    geoip=False,
                    locale="fr-FR",
                ),
                [],
            ),
            # Individual flag conflicts (both directions for booleans).
            (
                BrowserLaunchConfig(headless=True),
                BrowserLaunchConfig(headless=False),
                [FLAG_HEADED],
            ),
            (
                BrowserLaunchConfig(headless=False),
                BrowserLaunchConfig(headless=True),
                [FLAG_HEADED],
            ),
            (
                BrowserLaunchConfig(persistent=None),
                BrowserLaunchConfig(persistent="/tmp/p1"),
                [FLAG_PERSISTENT],
            ),
            (
                BrowserLaunchConfig(persistent="/tmp/p1"),
                BrowserLaunchConfig(persistent="/tmp/p2"),
                [FLAG_PERSISTENT],
            ),
            (
                BrowserLaunchConfig(proxy=None),
                BrowserLaunchConfig(proxy="http://127.0.0.1:8080"),
                [FLAG_PROXY],
            ),
            (
                BrowserLaunchConfig(proxy="http://127.0.0.1:8080"),
                BrowserLaunchConfig(proxy="http://127.0.0.1:9090"),
                [FLAG_PROXY],
            ),
            (
                BrowserLaunchConfig(geoip=True),
                BrowserLaunchConfig(geoip=False),
                [FLAG_NO_GEOIP],
            ),
            (
                BrowserLaunchConfig(geoip=False),
                BrowserLaunchConfig(geoip=True),
                [FLAG_NO_GEOIP],
            ),
            (
                BrowserLaunchConfig(locale=None),
                BrowserLaunchConfig(locale="ja-JP"),
                [FLAG_LOCALE],
            ),
            (
                BrowserLaunchConfig(locale="en-US"),
                BrowserLaunchConfig(locale="de-DE"),
                [FLAG_LOCALE],
            ),
            # Multiple simultaneous conflicts reported together in canonical order.
            (
                BrowserLaunchConfig(
                    headless=True,
                    persistent="/tmp/p1",
                    proxy="http://127.0.0.1:8080",
                    geoip=True,
                    locale="en-US",
                ),
                BrowserLaunchConfig(
                    headless=False,
                    persistent="/tmp/p2",
                    proxy="http://127.0.0.1:9090",
                    geoip=False,
                    locale="fr-FR",
                ),
                [
                    FLAG_HEADED,
                    FLAG_PERSISTENT,
                    FLAG_PROXY,
                    FLAG_NO_GEOIP,
                    FLAG_LOCALE,
                ],
            ),
        ],
    )
    def test_conflicts_with_matrix(
        self,
        active: BrowserLaunchConfig,
        incoming: BrowserLaunchConfig,
        expected_conflicts: list[str],
    ) -> None:
        assert incoming.conflicts_with(active) == expected_conflicts

    def test_launch_config_validators_and_clone_from_conflicts(
        self, tmp_path: Path
    ) -> None:
        seed1 = tmp_path / "seed1"
        seed2 = tmp_path / "seed2"
        seed1.mkdir()
        seed2.mkdir()

        cfg = BrowserLaunchConfig(clone_from=str(seed1))
        assert BrowserLaunchConfig(clone_from=str(seed1)).conflicts_with(cfg) == []
        assert BrowserLaunchConfig(clone_from=str(seed2)).conflicts_with(cfg) == [
            FLAG_CLONE_FROM
        ]
        assert BrowserLaunchConfig(clone_from=str(seed1)).conflicts_with(
            BrowserLaunchConfig(clone_from=None)
        ) == [FLAG_CLONE_FROM]

        with pytest.raises(ValidationError, match="not found"):
            _ = BrowserLaunchConfig(clone_from=str(tmp_path / "missing"))

        with pytest.raises(ValidationError, match="conflicts"):
            _ = BrowserLaunchConfig(
                persistent=str(tmp_path / "prof"), clone_from=str(seed1)
            )

    async def test_running_browser_allows_omitted_and_matching_and_rejects_conflict(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def _fail_load_or_create(*_args: object, **_kwargs: object) -> object:
            raise AssertionError("not persistent")

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)
        monkeypatch.setattr(browser_mod, "load_or_create", _fail_load_or_create)
        _FakeAsyncCamoufox.enter_calls = 0

        runtime = BrowserRuntime(browser_id="pool", shared=True)
        initial_cfg = BrowserLaunchConfig(
            headless=False,
            proxy="http://user:supersecret@127.0.0.1:8080",
            geoip=False,
            locale="en-US",
        )
        _ = await runtime.open_initial_or_new_tab(config=initial_cfg, session_name="w1")
        ctx = cast(_RecordingContext, cast(object, runtime.get_context()))
        assert len(ctx.pages) == 1

        # Omitted flags succeed and open a second Tab.
        _ = await runtime.open_initial_or_new_tab(
            config=BrowserLaunchConfig.from_optional(), session_name="w2"
        )
        assert len(ctx.pages) == 2

        # Matching explicit flags succeed and open a third Tab.
        _ = await runtime.open_initial_or_new_tab(config=initial_cfg, session_name="w3")
        assert len(ctx.pages) == 3

        # Conflicting flags fail loudly, open NO new Tab, log context, redact secrets.
        with (
            caplog.at_level(logging.WARNING, logger="camoufox_cli.browser"),
            pytest.raises(LaunchConfigConflictError) as exc_info,
        ):
            _ = await runtime.open_initial_or_new_tab(
                config=BrowserLaunchConfig(
                    proxy="http://other:pw@127.0.0.1:9090",
                    locale="fr-FR",
                ),
                session_name="w4",
            )

        msg = str(exc_info.value)
        assert "Shared Browser 'pool'" in msg
        assert FLAG_PROXY in msg
        assert FLAG_LOCALE in msg
        assert "supersecret" not in msg
        assert "other:pw" not in msg
        assert len(ctx.pages) == 3

        assert "Rejected conflicting launch flags" in caplog.text
        assert "session=w4 browser=pool shared=True" in caplog.text
        assert "supersecret" not in caplog.text
        assert "other:pw" not in caplog.text

        # Closing clears recorded config so relaunching with new flags succeeds.
        await runtime.close()
        assert runtime.launch_config is None
        _ = await runtime.open_initial_or_new_tab(
            config=BrowserLaunchConfig(headless=True, locale="fr-FR"),
            session_name="w1",
        )
        assert runtime.launch_config == BrowserLaunchConfig(
            headless=True, locale="fr-FR"
        )
        await runtime.close()

    async def test_concurrent_launch_second_caller_conflicting_flags_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_calls = 0

        class _SlowCamoufox(_FakeAsyncCamoufox):
            @override
            async def __aenter__(self) -> _LaunchBrowser:
                nonlocal enter_calls
                enter_calls += 1
                await asyncio.sleep(0.05)
                return await super().__aenter__()

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _SlowCamoufox)

        runtime = BrowserRuntime(browser_id="race", shared=True)

        async def _delayed_conflict() -> Page:
            await asyncio.sleep(0.01)
            return await runtime.open_initial_or_new_tab(
                config=BrowserLaunchConfig(locale="fr-FR"),
                session_name="w2",
            )

        res = await asyncio.gather(
            runtime.open_initial_or_new_tab(
                config=BrowserLaunchConfig(locale="en-US"),
                session_name="w1",
            ),
            _delayed_conflict(),
            return_exceptions=True,
        )
        assert enter_calls == 1
        assert isinstance(res[0], _LaunchPage)
        assert isinstance(res[1], LaunchConfigConflictError)
        assert res[1].conflicts == (FLAG_LOCALE,)
        ctx = cast(_RecordingContext, cast(object, runtime.get_context()))
        assert len(ctx.pages) == 1
        await runtime.close()

    async def test_session_ensure_tab_validates_launch_config_when_tab_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)

        runtime = BrowserRuntime(browser_id="solo", shared=False)
        session = Session(name="solo", browser=runtime)

        page1 = await session.ensure_tab(config=BrowserLaunchConfig(locale="en-US"))
        # Omitted and matching succeed on re-navigation.
        assert (
            await session.ensure_tab(config=BrowserLaunchConfig.from_optional())
            is page1
        )
        assert (
            await session.ensure_tab(config=BrowserLaunchConfig(locale="en-US"))
            is page1
        )

        # Conflicting flag on already-active Session raises before returning Tab.
        with pytest.raises(LaunchConfigConflictError) as exc_info:
            _ = await session.ensure_tab(config=BrowserLaunchConfig(headless=False))
        assert exc_info.value.conflicts == (FLAG_HEADED,)
        assert "Browser 'solo'" in str(exc_info.value)
        await runtime.close()
