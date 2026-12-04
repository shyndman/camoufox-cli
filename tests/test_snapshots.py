"""Unit tests for SnapshotStore and unified ARIA diffing."""

from __future__ import annotations

import os
from typing import cast

from playwright.async_api import Page

from camoufox_cli.refs import RefRegistry
from camoufox_cli.snapshots import SnapshotStore, compute_aria_diff


class _FakeLocator:
    def __init__(self, snapshot_text: str) -> None:
        self._snapshot_text: str = snapshot_text

    async def aria_snapshot(self, *, mode: str = "default") -> str:
        assert mode == "ai"
        return self._snapshot_text


class _FakePage:
    def __init__(self, body_snapshot: str) -> None:
        self.body_snapshot: str = body_snapshot
        self.scoped_snapshots: dict[str, str] = {}
        self.globals: dict[str, str] = {}

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            return _FakeLocator(self.body_snapshot)
        return _FakeLocator(self.scoped_snapshots[selector])

    async def evaluate(self, _js: str, arg: object = None) -> object:
        if isinstance(arg, list):
            pair = cast("list[str]", arg)
            key, fresh = pair[0], pair[1]
            if key not in self.globals:
                self.globals[key] = fresh
            return self.globals[key]
        return None

    def navigate(self, new_body_snapshot: str) -> None:
        self.globals.clear()
        self.body_snapshot = new_body_snapshot


def _as_page(fake: _FakePage) -> Page:
    return cast(Page, cast(object, fake))


class TestComputeAriaDiff:
    def test_shows_removed_and_added_lines_without_file_headers(self):
        before = (
            '- banner [ref=e1]:\n  - button "Accept" [ref=e2]\n- heading "Hi" [ref=e3]'
        )
        after = '- heading "Hi" [ref=e3]'
        diff = compute_aria_diff(before, after)
        assert not diff.startswith("---")
        assert "@@" in diff
        assert '-  - button "Accept" [ref=e2]' in diff

    def test_empty_when_identical(self):
        snap = '- heading "Hi" [ref=e1]'
        assert compute_aria_diff(snap, snap) == ""


class TestSnapshotStore:
    async def test_no_baseline_returns_full_and_writes_temp_file(self):
        store = SnapshotStore(session="unit-full")
        refs = RefRegistry()
        page = _FakePage('- heading "One" [ref=e1]\n- button "Go" [ref=e2]')
        try:
            outcome = await store.capture_after_action(
                _as_page(page), refs, before=None
            )
            assert outcome.kind == "full"
            assert outcome.content == page.body_snapshot
            assert os.path.exists(outcome.file_path)
            with open(outcome.file_path, encoding="utf-8") as f:
                assert f.read() == page.body_snapshot
        finally:
            store.cleanup()

    async def test_same_doc_with_shared_refs_returns_diff(self):
        store = SnapshotStore(session="unit-diff")
        refs = RefRegistry()
        initial = (
            "- generic [ref=e1]:\n"
            '  - button "Accept All" [ref=e2]\n'
            '  - heading "Main" [ref=e3]'
        )
        page = _FakePage(initial)
        try:
            _ = await store.capture_after_action(_as_page(page), refs, before=None)
            before_state = store.get_state(_as_page(page))
            assert before_state is not None

            page.body_snapshot = '- generic [ref=e1]:\n  - heading "Main" [ref=e3]'
            outcome = await store.capture_after_action(
                _as_page(page), refs, before_state
            )

            assert outcome.kind == "diff"
            assert outcome.content is not None
            assert '-  - button "Accept All" [ref=e2]' in outcome.content
            assert os.path.exists(outcome.file_path)
            with open(outcome.file_path, encoding="utf-8") as f:
                assert f.read() == page.body_snapshot
        finally:
            store.cleanup()

    async def test_same_doc_unchanged_reuses_file_path(self):
        store = SnapshotStore(session="unit-same")
        refs = RefRegistry()
        snap = '- heading "Static" [ref=e1]\n- button "Noop" [ref=e2]'
        page = _FakePage(snap)
        try:
            first = await store.capture_after_action(_as_page(page), refs, before=None)
            before_state = store.get_state(_as_page(page))
            second = await store.capture_after_action(
                _as_page(page), refs, before_state
            )

            assert second.kind == "unchanged"
            assert second.content is None
            assert second.file_path == first.file_path
        finally:
            store.cleanup()

    async def test_navigation_returns_full_even_when_ref_strings_collide(self):
        store = SnapshotStore(session="unit-nav")
        refs = RefRegistry()
        page = _FakePage('- heading "Page 1" [ref=e1]\n- link "Next" [ref=e2]')
        try:
            _ = await store.capture_after_action(_as_page(page), refs, before=None)
            before_state = store.get_state(_as_page(page))

            # New document resets Playwright's ref counter back to e1, e2.
            page.navigate('- heading "Page 2" [ref=e1]\n- button "Save" [ref=e2]')
            outcome = await store.capture_after_action(
                _as_page(page), refs, before_state
            )

            assert outcome.kind == "full"
            assert outcome.content == page.body_snapshot
        finally:
            store.cleanup()

    async def test_same_doc_with_zero_shared_refs_returns_full(self):
        store = SnapshotStore(session="unit-disjoint")
        refs = RefRegistry()
        page = _FakePage('- heading "Old" [ref=e1]')
        try:
            _ = await store.capture_after_action(_as_page(page), refs, before=None)
            before_state = store.get_state(_as_page(page))

            page.body_snapshot = '- heading "New" [ref=e9]'
            outcome = await store.capture_after_action(
                _as_page(page), refs, before_state
            )

            assert outcome.kind == "full"
            assert outcome.content == page.body_snapshot
        finally:
            store.cleanup()

    async def test_explicit_capture_always_returns_full_and_supports_interactive(self):
        store = SnapshotStore(session="unit-explicit")
        refs = RefRegistry()
        full = '- heading "Title" [ref=e1]\n- button "Click" [ref=e2]'
        page = _FakePage(full)
        try:
            first = await store.capture_explicit(_as_page(page), refs)
            second = await store.capture_explicit(
                _as_page(page), refs, interactive=True
            )

            assert first.kind == "full"
            assert first.content == full
            assert second.kind == "full"
            assert second.content == '- button "Click" [ref=e2]'
            assert second.file_path == first.file_path
        finally:
            store.cleanup()

    async def test_explicit_scoped_preserves_body_baseline(self):
        store = SnapshotStore(session="unit-scoped")
        refs = RefRegistry()
        full = '- heading "Title" [ref=e1]\n- button "Click" [ref=e2]'
        page = _FakePage(full)
        page.scoped_snapshots["form"] = '- button "Click" [ref=e2]'
        try:
            _ = await store.capture_explicit(_as_page(page), refs)
            baseline = store.get_state(_as_page(page))
            scoped = await store.capture_explicit(_as_page(page), refs, selector="form")
            assert scoped.content == '- button "Click" [ref=e2]'
            assert store.get_state(_as_page(page)) == baseline
        finally:
            store.cleanup()

    async def test_cleanup_removes_temp_directory(self):
        store = SnapshotStore(session="unit-cleanup")
        refs = RefRegistry()
        page = _FakePage('- heading "Hi" [ref=e1]')
        outcome = await store.capture_after_action(_as_page(page), refs, before=None)
        snap_dir = os.path.dirname(outcome.file_path)
        assert os.path.isdir(snap_dir)
        store.cleanup()
        assert not os.path.exists(snap_dir)
