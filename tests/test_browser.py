"""Tests for BrowserManager tab/page bookkeeping without launching a browser."""

import asyncio
import os
from pathlib import Path
from typing import cast, override

import pytest
from playwright.async_api import BrowserContext, Page

import camoufox_cli.browser as browser_mod
from camoufox_cli.browser import PROFILE_LOCK_FILES, BrowserManager
from camoufox_cli.types import BrowserLaunchConfig, ProxySettings


class FakePage:
    def __init__(self, url: str) -> None:
        self.url: str = url
        self.closed: bool = False

    async def bring_to_front(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self._pages: list[FakePage] = pages

    @property
    def pages(self) -> list[FakePage]:
        return self._pages


def _manager(pages: list[FakePage], active: FakePage) -> BrowserManager:
    manager = BrowserManager.__new__(BrowserManager)
    # Duck-typed fakes stand in for the real Playwright objects; cast through
    # object since the fakes only implement the slice of API these tests touch.
    manager._context = cast(BrowserContext, cast(object, FakeContext(pages)))
    manager._page = cast(Page, cast(object, active))
    return manager


class TestCloseCurrentTab:
    async def test_normal_close_switches_to_neighbor(self) -> None:
        a, b, c = FakePage("https://a"), FakePage("https://b"), FakePage("https://c")
        manager = _manager([a, b, c], c)

        await manager.close_current_tab()

        assert c.closed is True
        assert manager.get_page() is b

    async def test_external_close_recovers_without_crash(self) -> None:
        """Active tab closed externally is not in ctx.pages; promote a survivor."""
        a, b = FakePage("https://a"), FakePage("https://b")
        gone = FakePage("https://gone")
        manager = _manager([a, b], gone)

        await manager.close_current_tab()

        assert manager.get_page() in (a, b)
        # The tab is already gone; we must not call close() on it.
        assert gone.closed is False

    async def test_refuses_to_close_last_tab(self) -> None:
        only = FakePage("https://only")
        manager = _manager([only], only)

        with pytest.raises(RuntimeError, match="last tab"):
            await manager.close_current_tab()


class _RecordingContext:
    def __init__(self) -> None:
        self.extra_headers_calls: list[dict[str, str]] = []

    def set_extra_http_headers(self, headers: dict[str, str]) -> None:
        self.extra_headers_calls.append(headers)


class _LaunchPage:
    def __init__(self, context: _RecordingContext) -> None:
        self.context: _RecordingContext = context


class _LaunchBrowser:
    def __init__(self, context: _RecordingContext) -> None:
        self._context: _RecordingContext = context

    async def new_page(self) -> _LaunchPage:
        return _LaunchPage(self._context)


class _FakeAsyncCamoufox:
    """Stand-in for camoufox.async_api.AsyncCamoufox capturing launch kwargs."""

    last_kwargs: "dict[str, object] | None" = None

    def __init__(self, **kwargs: object) -> None:
        type(self).last_kwargs = kwargs
        self._context: _RecordingContext = _RecordingContext()

    async def __aenter__(self) -> _LaunchBrowser:
        return _LaunchBrowser(self._context)

    async def __aexit__(self, *exc: object) -> bool:
        return False


class TestProxyCredentialScoping:
    """Regression for issue #1: an authenticated proxy must NOT install a
    context-wide Proxy-Authorization header (which Playwright broadcasts to
    every origin). Native proxy auth via the launch kwarg handles the CONNECT
    tunnel instead."""

    async def _launch(self, monkeypatch: pytest.MonkeyPatch) -> BrowserManager:
        import camoufox_cli.browser as browser_mod

        monkeypatch.setattr(browser_mod, "_ensure_browser_installed", lambda: None)
        monkeypatch.setattr(browser_mod, "AsyncCamoufox", _FakeAsyncCamoufox)
        _FakeAsyncCamoufox.last_kwargs = None
        mgr = BrowserManager(
            proxy="http://user:secretpass@proxy.example:8899", geoip=False
        )
        await mgr.launch(headless=True)
        return mgr

    async def test_no_proxy_authorization_header_is_broadcast(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mgr = await self._launch(monkeypatch)
        # The fake camoufox wires a _RecordingContext in as the page context.
        context = cast(_RecordingContext, cast(object, mgr.get_context()))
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

        mgr = BrowserManager(session="work")
        cfg = BrowserLaunchConfig(headless=True, clone_from=str(src), locale="fr-FR")
        await mgr.launch(config=cfg)

        assert mgr.is_running is True
        assert mgr.launch_config == cfg
        eph = mgr._ephemeral_dir
        assert eph is not None
        assert (Path(eph) / "cookies.sqlite").read_text() == "marker"
        for lock_name in PROFILE_LOCK_FILES:
            assert not (Path(eph) / lock_name).exists()

        kwargs = _FakeAsyncCamoufox.last_kwargs
        assert kwargs is not None
        assert kwargs["user_data_dir"] == eph
        assert kwargs["persistent_context"] is True

        await mgr.close()
        assert not os.path.exists(eph)
        assert mgr._ephemeral_dir is None
        assert mgr.is_running is False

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

        mgr = BrowserManager(session="retry")
        cfg = BrowserLaunchConfig(headless=True, clone_from=str(src))
        with pytest.raises(RuntimeError, match="boom on enter"):
            await mgr.launch(config=cfg)

        assert mgr.is_running is False
        assert mgr.launch_config is None
        assert mgr._ephemeral_dir is None

        await mgr.launch(config=cfg)
        assert mgr.is_running is True
        assert mgr._ephemeral_dir is not None
        eph = mgr._ephemeral_dir
        await mgr.close()
        assert not os.path.exists(eph)

    async def test_launch_rollback_calls_aexit_when_new_page_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aexit_calls = 0

        class _BrokenBrowser:
            async def new_page(self) -> _LaunchPage:
                raise RuntimeError("new_page failed")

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

        mgr = BrowserManager(session="s1")
        with pytest.raises(RuntimeError, match="new_page failed"):
            await mgr.launch(config=BrowserLaunchConfig(headless=True))

        assert aexit_calls == 1
        assert mgr.is_running is False
        assert mgr._context is None
        assert mgr._page is None
        assert mgr.launch_config is None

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

        mgr = BrowserManager(session="concurrent")
        cfg = BrowserLaunchConfig(headless=True)
        _ = await asyncio.gather(mgr.launch(config=cfg), mgr.launch(config=cfg))
        assert enter_calls == 1
        await mgr.close()
