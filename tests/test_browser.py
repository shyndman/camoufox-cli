"""Tests for BrowserRuntime and Session Tab bookkeeping without launching a browser."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast, override

import pytest
from camoufox.async_api import AsyncCamoufox
from playwright.async_api import BrowserContext, Page

import camoufox_cli.browser as browser_mod
from camoufox_cli.browser import PROFILE_LOCK_FILES, BrowserRuntime
from camoufox_cli.session import _MAX_HISTORY, Session
from camoufox_cli.types import BrowserLaunchConfig, ProxySettings


class FakePage:
    def __init__(
        self,
        url: str,
        title: str = "Title",
        *,
        context: FakeContext | None = None,
    ) -> None:
        self.url: str = url
        self._title: str = title
        self.context: FakeContext | None = context
        self.closed: bool = False
        self.brought_to_front: int = 0
        self._listeners: dict[str, list[Callable[[FakePage], None]]] = {}

    def on(self, event: str, fn: Callable[[FakePage], None]) -> None:
        self._listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn: Callable[[FakePage], None]) -> None:
        handlers = self._listeners.get(event)
        if handlers is not None and fn in handlers:
            handlers.remove(fn)

    def emit_popup(self, url: str, title: str = "Popup") -> FakePage:
        popup = FakePage(url, title, context=self.context)
        if self.context is not None:
            self.context.pages.append(popup)
        for handler in list(self._listeners.get("popup", [])):
            handler(popup)
        return popup

    def emit_close(self) -> None:
        self.closed = True
        if self.context is not None and self in self.context.pages:
            self.context.pages.remove(self)
        for handler in list(self._listeners.get("close", [])):
            handler(self)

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
    runtime._camoufox = cast(AsyncCamoufox, object())
    runtime._context = cast(BrowserContext, cast(object, FakeContext(pages)))
    session = Session(name=name, browser=runtime, share=share)
    session._tabs = [cast(Page, cast(object, p)) for p in owned]
    session._active_tab = cast(Page, cast(object, active))
    return session


class TestCloseCurrentTab:
    async def test_normal_close_switches_to_neighbor_and_resets_refs_history(
        self,
    ) -> None:
        a, b, c = FakePage("https://a"), FakePage("https://b"), FakePage("https://c")
        session = _session_with_pages([a, b, c], [a, b, c], c)
        _ = session.refs.load_from_ai_snapshot('- button "Go" [ref=e1]')
        session.push_history("https://c")
        session.push_history("https://c2")

        has_survivor = await session.close_current_tab()

        assert has_survivor is True
        assert c.closed is True
        assert session.get_page() is b
        assert session.refs.resolve("@e1") is None
        assert session._history == ["https://b"]
        assert session._history_index == 0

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
        _ = session.refs.load_from_ai_snapshot('- button "Go" [ref=e1]')
        session.push_history("https://only")

        has_survivor = await session.close_current_tab()

        assert has_survivor is False
        assert only.closed is True
        assert session.has_tabs is False
        assert session.refs.resolve("@e1") is None
        assert session._history == []
        with pytest.raises(RuntimeError, match="no open Tab"):
            _ = session.get_page()


class _RecordingContext:
    def __init__(self) -> None:
        self.extra_headers_calls: list[dict[str, str]] = []
        self.pages: list[_LaunchPage] = []

    def set_extra_http_headers(self, headers: dict[str, str]) -> None:
        self.extra_headers_calls.append(headers)

    async def new_page(self) -> _LaunchPage:
        page = _LaunchPage(self, url=f"about:blank#{len(self.pages)}")
        self.pages.append(page)
        return page


class _LaunchPage:
    def __init__(self, context: _RecordingContext, url: str = "about:blank") -> None:
        self.context: _RecordingContext = context
        self.url: str = url
        self.brought_to_front: int = 0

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

    last_kwargs: dict[str, object] | None = None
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
        s2._tabs = [cast(Page, cast(object, other))]
        s2._active_tab = cast(Page, cast(object, other))

        tabs1 = await s1.get_tabs()
        tabs2 = await s2.get_tabs()
        assert [t["url"] for t in tabs1] == ["https://one", "https://two"]
        assert [t["url"] for t in tabs2] == ["https://other"]

        _ = s1.refs.load_from_ai_snapshot('- button "Btn" [ref=e1]')
        s1.push_history("https://one")
        s1.push_history("https://one/sub")

        # Switching to already-active tab keeps refs/history intact.
        _ = await s1.switch_to_tab(0)
        assert s1.refs.resolve("@e1") is not None
        assert s1._history == ["https://one", "https://one/sub"]

        # Switching to a different owned tab clears refs and resets history.
        _ = await s1.switch_to_tab(1)
        assert s1.get_page() is p2
        assert p2.brought_to_front == 1
        assert s1.refs.resolve("@e1") is None
        assert s1._history == ["https://two"]

        with pytest.raises(IndexError, match="out of range"):
            _ = await s2.switch_to_tab(1)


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
        _ = await runtime.open_initial_or_new_tab(headless=True)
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
        assert runtime._context is None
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


def _shared_fake_sessions(
    *,
    monkeypatch: pytest.MonkeyPatch,
    on_empty_s1: Callable[[Session], None] | None = None,
    on_empty_s2: Callable[[Session], None] | None = None,
) -> tuple[FakeContext, Session, Session, list[FakePage]]:
    ctx = FakeContext([])
    runtime = BrowserRuntime(browser_id="pool", shared=True)
    runtime._camoufox = cast(AsyncCamoufox, object())
    runtime._context = cast(BrowserContext, cast(object, ctx))

    opened: list[FakePage] = []

    async def _open_tab(
        config: BrowserLaunchConfig | None = None, *, headless: bool = True
    ) -> Page:
        del config, headless
        page = FakePage(f"https://tab/{len(opened)}", f"Tab{len(opened)}", context=ctx)
        ctx.pages.append(page)
        opened.append(page)
        return cast(Page, cast(object, page))

    monkeypatch.setattr(runtime, "open_initial_or_new_tab", _open_tab)

    s1 = Session(name="w1", browser=runtime, share="pool", on_empty=on_empty_s1)
    s2 = Session(name="w2", browser=runtime, share="pool", on_empty=on_empty_s2)
    return ctx, s1, s2, opened


class TestPopupAndExternalCloseTracking:
    async def test_popup_and_nested_popup_attributed_only_to_opener_session(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _ctx, s1, s2, opened = _shared_fake_sessions(monkeypatch=monkeypatch)
        _ = await s1.ensure_tab()
        _ = await s2.ensure_tab()
        p1, p2 = opened[0], opened[1]

        # Seed initial per-Session tab signatures.
        assert await s1.tabs_if_changed() is not None
        assert await s2.tabs_if_changed() is not None

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            popup1 = p1.emit_popup("https://popup1", "Popup1")
            popup2 = popup1.emit_popup("https://popup2", "Popup2")

        # Popups belong strictly to w1 (active tab stays on opener p1).
        assert s1.get_page() is cast(Page, cast(object, p1))
        assert s2.get_page() is cast(Page, cast(object, p2))
        tabs1 = await s1.get_tabs()
        tabs2 = await s2.get_tabs()
        assert [t["url"] for t in tabs1] == [
            "https://tab/0",
            "https://popup1",
            "https://popup2",
        ]
        assert [t["url"] for t in tabs2] == ["https://tab/1"]

        # Only w1 sees a tab-change diff; w2 remains untouched.
        changed1 = await s1.tabs_if_changed()
        assert changed1 is not None and len(changed1) == 3
        assert await s2.tabs_if_changed() is None

        assert "session=w1 browser=pool" in caplog.text
        assert popup2.url in caplog.text

    async def test_external_close_of_inactive_tab_keeps_active_refs_and_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ctx, s1, s2, opened = _shared_fake_sessions(monkeypatch=monkeypatch)
        _ = await s1.ensure_tab()
        _ = await s2.ensure_tab()
        p1 = opened[0]
        popup = p1.emit_popup("https://popup", "Popup")
        _ = await s1.tabs_if_changed()
        _ = await s2.tabs_if_changed()

        _ = s1.refs.load_from_ai_snapshot('- button "Stay" [ref=e1]')
        s1.push_history("https://tab/0")
        s1.push_history("https://tab/0/next")

        popup.emit_close()

        assert s1.get_page() is cast(Page, cast(object, p1))
        assert s1.refs.resolve("@e1") is not None
        assert s1._history == ["https://tab/0", "https://tab/0/next"]
        changed1 = await s1.tabs_if_changed()
        assert changed1 is not None
        assert [t["url"] for t in changed1] == ["https://tab/0"]
        assert await s2.tabs_if_changed() is None

    async def test_external_close_of_active_tab_promotes_survivor_and_resets_refs(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _ctx, s1, s2, opened = _shared_fake_sessions(monkeypatch=monkeypatch)
        _ = await s1.ensure_tab()
        _ = await s2.ensure_tab()
        p1 = opened[0]
        popup = p1.emit_popup("https://popup", "Popup")
        _ = await s1.switch_to_tab(1)
        _ = await s1.tabs_if_changed()
        _ = await s2.tabs_if_changed()

        _ = s1.refs.load_from_ai_snapshot('- button "PopupBtn" [ref=e1]')
        s1.push_history("https://popup/step2")

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            popup.emit_close()

        assert s1.has_tabs is True
        assert s1.get_page() is cast(Page, cast(object, p1))
        assert s1.refs.resolve("@e1") is None
        assert s1._history == ["https://tab/0"]
        changed1 = await s1.tabs_if_changed()
        assert changed1 is not None
        assert [t["url"] for t in changed1] == ["https://tab/0"]
        assert await s2.tabs_if_changed() is None
        assert "session=w1 browser=pool" in caplog.text

    async def test_external_close_of_last_tab_clears_state_and_invokes_on_empty(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        emptied: list[Session] = []
        _ctx, s1, s2, opened = _shared_fake_sessions(
            monkeypatch=monkeypatch, on_empty_s1=emptied.append
        )
        _ = await s1.ensure_tab()
        _ = await s2.ensure_tab()
        p1 = opened[0]
        _ = s1.refs.load_from_ai_snapshot('- button "Go" [ref=e1]')
        s1.push_history("https://tab/0")

        with caplog.at_level(logging.INFO, logger="camoufox_cli.session"):
            p1.emit_close()

        assert emptied == [s1]
        assert s1.has_tabs is False
        assert s1.refs.resolve("@e1") is None
        assert s1._history == []
        assert s2.has_tabs is True
        assert "session=w1 browser=pool" in caplog.text

    async def test_intentional_close_untracks_listeners_without_firing_on_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        emptied: list[Session] = []
        _ctx, s1, s2, opened = _shared_fake_sessions(
            monkeypatch=monkeypatch,
            on_empty_s1=emptied.append,
            on_empty_s2=emptied.append,
        )
        _ = await s1.ensure_tab()
        _ = await s2.ensure_tab()
        p1, p2 = opened[0], opened[1]

        has_survivor = await s1.close_current_tab()
        assert has_survivor is False
        assert p1.closed is True

        await s2.close()
        assert p2.closed is True
        assert emptied == []
