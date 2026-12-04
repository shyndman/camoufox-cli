"""Snapshot persistence, unified ARIA diffing, and per-page state tracking."""

from __future__ import annotations

import difflib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Literal
from weakref import WeakKeyDictionary

from playwright.async_api import Page

from .observer import get_or_stamp_doc_id
from .refs import RefRegistry, filter_interactive_snapshot

logger = logging.getLogger(__name__)

DIFF_CONTEXT_LINES: int = 2
_UNIFIED_DIFF_HEADER_LINES: int = 2
SNAPSHOT_DIR_PREFIX: str = "camoufox-cli-snapshots-"


@dataclass(frozen=True)
class _BodyCapture:
    doc_id: str
    aria_text: str
    refs: frozenset[str]


@dataclass(frozen=True)
class PageSnapshotState:
    """Last captured body snapshot state for a single Page."""

    doc_id: str
    aria_text: str
    refs: frozenset[str]
    file_path: str


@dataclass(frozen=True)
class SnapshotOutcome:
    """Result of capturing a snapshot explicitly or after an action."""

    kind: Literal["full", "diff", "unchanged"]
    content: str | None
    file_path: str


def compute_aria_diff(before: str, after: str) -> str:
    """Compute a compact unified diff between two ARIA snapshot strings."""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            n=DIFF_CONTEXT_LINES,
            lineterm="",
        )
    )
    body = (
        lines[_UNIFIED_DIFF_HEADER_LINES:]
        if len(lines) > _UNIFIED_DIFF_HEADER_LINES
        else lines
    )
    return "\n".join(body)


class SnapshotStore:
    """Stores per-page snapshot baselines and writes full YAML snapshots to temp."""

    def __init__(self, session: str | None = None) -> None:
        self._prefix: str = (
            f"camoufox-cli-{session}-snapshots-" if session else SNAPSHOT_DIR_PREFIX
        )
        self._dir: str | None = None
        self._counter: int = 0
        self._by_page: WeakKeyDictionary[Page, PageSnapshotState] = WeakKeyDictionary()

    def get_state(self, page: Page) -> PageSnapshotState | None:
        """Return the last recorded body snapshot state for ``page``, if any."""
        return self._by_page.get(page)

    async def capture_explicit(
        self,
        page: Page,
        refs: RefRegistry,
        *,
        selector: str | None = None,
        interactive: bool = False,
    ) -> SnapshotOutcome:
        """Capture a full snapshot for the explicit ``snapshot`` command."""
        if selector is not None:
            scoped_aria = await page.locator(selector).aria_snapshot(mode="ai")
            _ = refs.load_from_ai_snapshot(scoped_aria)
            file_path = self._write_snapshot_file(scoped_aria)
            content = (
                filter_interactive_snapshot(scoped_aria) if interactive else scoped_aria
            )
            logger.info(
                "Captured explicit scoped snapshot (%s, file=%s)", selector, file_path
            )
            return SnapshotOutcome(kind="full", content=content, file_path=file_path)

        capture = await self._capture_body(page, refs)

        prev = self._by_page.get(page)
        if (
            prev is not None
            and prev.doc_id == capture.doc_id
            and prev.aria_text == capture.aria_text
        ):
            file_path = prev.file_path
        else:
            file_path = self._write_snapshot_file(capture.aria_text)

        self._by_page[page] = PageSnapshotState(
            doc_id=capture.doc_id,
            aria_text=capture.aria_text,
            refs=capture.refs,
            file_path=file_path,
        )
        content = (
            filter_interactive_snapshot(capture.aria_text)
            if interactive
            else capture.aria_text
        )
        logger.info(
            "Captured explicit snapshot (doc=%s, interactive=%s, refs=%d, file=%s)",
            capture.doc_id,
            interactive,
            len(capture.refs),
            file_path,
        )
        return SnapshotOutcome(kind="full", content=content, file_path=file_path)

    async def capture_after_action(
        self,
        page: Page,
        refs: RefRegistry,
        before: PageSnapshotState | None,
    ) -> SnapshotOutcome:
        """Capture post-action state and decide between unchanged, diff, or full."""
        capture = await self._capture_body(page, refs)
        same_doc = before is not None and before.doc_id == capture.doc_id

        if same_doc and before is not None and capture.aria_text == before.aria_text:
            self._by_page[page] = PageSnapshotState(
                doc_id=capture.doc_id,
                aria_text=capture.aria_text,
                refs=capture.refs,
                file_path=before.file_path,
            )
            logger.info(
                "Snapshot unchanged (doc=%s, file=%s)",
                capture.doc_id,
                before.file_path,
            )
            return SnapshotOutcome(
                kind="unchanged", content=None, file_path=before.file_path
            )

        file_path = self._write_snapshot_file(capture.aria_text)
        after_state = PageSnapshotState(
            doc_id=capture.doc_id,
            aria_text=capture.aria_text,
            refs=capture.refs,
            file_path=file_path,
        )
        self._by_page[page] = after_state
        return self._format_changed_outcome(
            after=after_state, before=before, same_doc=same_doc
        )

    async def _capture_body(self, page: Page, refs: RefRegistry) -> _BodyCapture:
        doc_id = await get_or_stamp_doc_id(page)
        aria_text = await page.locator("body").aria_snapshot(mode="ai")
        loaded_refs = refs.load_from_ai_snapshot(aria_text)
        return _BodyCapture(doc_id=doc_id, aria_text=aria_text, refs=loaded_refs)

    def _format_changed_outcome(
        self,
        *,
        after: PageSnapshotState,
        before: PageSnapshotState | None,
        same_doc: bool,
    ) -> SnapshotOutcome:
        shared_refs: frozenset[str] = (
            before.refs & after.refs if same_doc and before is not None else frozenset()
        )
        if same_doc and shared_refs and before is not None:
            diff_text = compute_aria_diff(before.aria_text, after.aria_text)
            logger.info(
                "Returning snapshot diff (doc=%s, shared_refs=%d, "
                + "diff_lines=%d, file=%s)",
                after.doc_id,
                len(shared_refs),
                len(diff_text.splitlines()),
                after.file_path,
            )
            return SnapshotOutcome(
                kind="diff", content=diff_text, file_path=after.file_path
            )

        reason = (
            "no-baseline"
            if before is None
            else "document-changed"
            if not same_doc
            else "no-shared-refs"
        )
        logger.info(
            "Returning full snapshot (doc=%s, reason=%s, refs=%d, file=%s)",
            after.doc_id,
            reason,
            len(after.refs),
            after.file_path,
        )
        return SnapshotOutcome(
            kind="full", content=after.aria_text, file_path=after.file_path
        )

    def cleanup(self) -> None:
        """Delete the temporary snapshot directory and clear per-page state."""
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            logger.info("Cleaned up snapshot directory %s", self._dir)
            self._dir = None
        self._by_page.clear()

    def _write_snapshot_file(self, content: str) -> str:
        if self._dir is None:
            self._dir = tempfile.mkdtemp(prefix=self._prefix)

        self._counter += 1
        path = os.path.join(self._dir, f"snapshot-{self._counter:04d}.yml")
        with open(path, "w", encoding="utf-8") as f:
            _ = f.write(content)

        logger.debug("Wrote snapshot %s (%d bytes)", path, len(content.encode("utf-8")))
        return path
