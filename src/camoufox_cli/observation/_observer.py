"""Unified Tab observation: settling, document IDs, snapshots, diffs, and @refs."""

from __future__ import annotations

import difflib
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, cast
from weakref import WeakKeyDictionary

from playwright.async_api import Page

from ._settler import (
    DEFAULT_SETTLE_CONFIG,
    MonotonicClock,
    SettleConfig,
    SettleResult,
    TabSettler,
)

logger = logging.getLogger(__name__)

_DOC_ID_SYMBOL_KEY: str = "camoufox.docId"
_DIFF_CONTEXT_LINES: int = 2
_UNIFIED_DIFF_HEADER_LINES: int = 2
_SNAPSHOT_DIR_PREFIX: str = "camoufox-cli-snapshots-"

_STAMP_DOC_ID_JS = """([key, freshId]) => {
    const sym = Symbol.for(key);
    if (!globalThis[sym]) {
        globalThis[sym] = freshId;
    }
    return globalThis[sym];
}"""

# Roles considered "interactive" for snapshot -i
_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "link",
        "button",
        "combobox",
        "textbox",
        "textarea",
        "checkbox",
        "radio",
        "switch",
        "slider",
        "tab",
        "tabpanel",
        "menuitem",
        "option",
        "select",
        "listbox",
        "searchbox",
    }
)

# Matches Playwright mode="ai" lines like:
#   - link "About" [ref=e3] [cursor=pointer]:
#   - heading "Test Page" [level=1] [ref=e2]
#   - generic [active] [ref=e1]:
_AI_ARIA_LINE_RE = re.compile(
    r"^\s*-\s+"
    + r"(?P<role>\w+)"
    + r'(?:\s+"(?P<name>(?:[^"\\]|\\.)*)")?'
    + r"(?:\s+\[[^\]]+\])*?\s+\[ref=(?P<ref>e\d+)\]"
)


@dataclass(frozen=True)
class RefEntry:
    """Metadata for a single ref extracted from an ``aria_snapshot(mode="ai")``."""

    ref: str  # e.g. "e1"
    role: str  # e.g. "link"
    name: str  # e.g. "About"
    nth: int = 0  # index among duplicate role+name entries


@dataclass(frozen=True)
class SnapshotOutcome:
    """Result of capturing a snapshot explicitly or after an action."""

    kind: Literal["full", "diff", "unchanged"]
    content: str | None
    file_path: str


@dataclass(frozen=True)
class SettledTab:
    """Post-action observation for the settled active Tab."""

    tab: Page
    url: str
    tab_changed: bool
    url_changed: bool
    settle: SettleResult
    snapshot: SnapshotOutcome


@dataclass(frozen=True)
class ActionObservation[T]:
    """Result of running an action inside ``TabObserver.observe_action``."""

    value: T
    settled: SettledTab | None


@dataclass(frozen=True)
class _BodyCapture:
    doc_id: str
    aria_text: str
    refs: frozenset[str]

    def to_state(self, file_path: str) -> _TabSnapshotState:
        return _TabSnapshotState(
            doc_id=self.doc_id,
            aria_text=self.aria_text,
            refs=self.refs,
            file_path=file_path,
        )


@dataclass(frozen=True)
class _TabSnapshotState:
    doc_id: str
    aria_text: str
    refs: frozenset[str]
    file_path: str


async def _stamp_doc_id(tab: Page) -> str:
    """Return the current document's Symbol-backed ID, stamping one if absent."""
    fresh_id = uuid.uuid4().hex
    return cast(
        "str", await tab.evaluate(_STAMP_DOC_ID_JS, [_DOC_ID_SYMBOL_KEY, fresh_id])
    )


def _compute_aria_diff(before: str, after: str) -> str:
    """Compute a compact unified diff between two ARIA snapshot strings."""
    lines = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            n=_DIFF_CONTEXT_LINES,
            lineterm="",
        )
    )
    body = (
        lines[_UNIFIED_DIFF_HEADER_LINES:]
        if len(lines) > _UNIFIED_DIFF_HEADER_LINES
        else lines
    )
    return "\n".join(body)


def _filter_interactive_snapshot(ai_aria_text: str) -> str:
    """Filter an ``aria_snapshot(mode="ai")`` string to interactive role lines."""
    filtered: list[str] = []

    for line in ai_aria_text.splitlines():
        match = _AI_ARIA_LINE_RE.match(line)
        if match and match.group("role") in _INTERACTIVE_ROLES:
            filtered.append(line)

    return "\n".join(filtered)


def _parse_ai_refs(ai_aria_text: str) -> dict[str, RefEntry]:
    """Parse ``[ref=eN]`` entries from ``aria_snapshot(mode="ai")`` output."""
    entries: dict[str, RefEntry] = {}
    seen: dict[tuple[str, str], int] = {}

    for line in ai_aria_text.splitlines():
        match = _AI_ARIA_LINE_RE.match(line)
        if not match:
            continue

        role = match.group("role")
        name = match.group("name") or ""
        ref = match.group("ref")

        key = (role, name)
        nth = seen.get(key, 0)
        seen[key] = nth + 1

        entries[ref] = RefEntry(ref=ref, role=role, name=name, nth=nth)

    logger.debug("Indexed %d refs from AI snapshot", len(entries))
    return entries


class TabObserver:
    """Cohesive Tab observer owning settling, doc IDs, snapshots, and @refs."""

    def __init__(
        self,
        *,
        session: str | None = None,
        settle_config: SettleConfig = DEFAULT_SETTLE_CONFIG,
        clock: MonotonicClock = time.monotonic,
    ) -> None:
        self._prefix: str = (
            f"camoufox-cli-{session}-snapshots-" if session else _SNAPSHOT_DIR_PREFIX
        )
        self._settle_config: SettleConfig = settle_config
        self._clock: MonotonicClock = clock
        self._dir: str | None = None
        self._counter: int = 0
        self._by_tab: WeakKeyDictionary[Page, _TabSnapshotState] = WeakKeyDictionary()
        self._refs: dict[str, RefEntry] = {}

    async def observe_action[T](
        self,
        get_active_tab: Callable[[], Page | None],
        action: Callable[[], Awaitable[T]],
        *,
        should_observe: Callable[[T], bool] | None = None,
    ) -> ActionObservation[T]:
        """Run ``action``, settle the active Tab, and capture its snapshot."""
        tab_before = get_active_tab()
        url_before = tab_before.url if tab_before is not None else None
        before_state = self._by_tab.get(tab_before) if tab_before is not None else None

        settler: TabSettler | None = None
        armed_tab: Page | None = None
        if tab_before is not None:
            settler = await self._arm_settler(tab_before)
            armed_tab = tab_before

        try:
            value = await action()
            if should_observe is not None and not should_observe(value):
                logger.debug(
                    "Skipping settle/snapshot because action chose not to observe"
                )
                return ActionObservation(value=value, settled=None)

            tab_after = get_active_tab()
            if tab_after is None:
                logger.debug("Skipping settle/snapshot because no active Tab remains")
                return ActionObservation(value=value, settled=None)

            tab_changed = tab_after is not tab_before
            if settler is None or tab_changed:
                if settler is not None and armed_tab is not None:
                    await settler.disarm(armed_tab)
                settler = await self._arm_settler(tab_after)
                armed_tab = tab_after
                baseline: _TabSnapshotState | None = None
            else:
                baseline = before_state

            settled = await self._settle_and_capture(
                settler=settler,
                tab_after=tab_after,
                tab_changed=tab_changed,
                url_before=url_before,
                baseline=baseline,
            )
            return ActionObservation(value=value, settled=settled)
        finally:
            if settler is not None and armed_tab is not None:
                await settler.disarm(armed_tab)

    async def _settle_and_capture(
        self,
        *,
        settler: TabSettler,
        tab_after: Page,
        tab_changed: bool,
        url_before: str | None,
        baseline: _TabSnapshotState | None,
    ) -> SettledTab:
        settle_result = await settler.wait_until_settled(tab_after)
        snapshot = await self._capture_after_action(tab_after, baseline)
        url_after = tab_after.url
        return SettledTab(
            tab=tab_after,
            url=url_after,
            tab_changed=tab_changed,
            url_changed=not tab_changed and url_after != url_before,
            settle=settle_result,
            snapshot=snapshot,
        )

    async def capture_snapshot(
        self,
        tab: Page,
        *,
        selector: str | None = None,
        interactive: bool = False,
    ) -> SnapshotOutcome:
        """Capture a full snapshot for the explicit ``snapshot`` command."""
        if selector is not None:
            scoped_aria = await tab.locator(selector).aria_snapshot(mode="ai")
            self._refs = _parse_ai_refs(scoped_aria)
            file_path = self._write_snapshot_file(scoped_aria)
            content = (
                _filter_interactive_snapshot(scoped_aria)
                if interactive
                else scoped_aria
            )
            logger.info(
                "Captured explicit scoped snapshot (%s, refs=%d, file=%s)",
                selector,
                len(self._refs),
                file_path,
            )
            return SnapshotOutcome(kind="full", content=content, file_path=file_path)

        capture = await self._capture_body(tab)
        prev = self._by_tab.get(tab)
        if (
            prev is not None
            and prev.doc_id == capture.doc_id
            and prev.aria_text == capture.aria_text
        ):
            file_path = prev.file_path
        else:
            file_path = self._write_snapshot_file(capture.aria_text)

        self._by_tab[tab] = capture.to_state(file_path)
        content = (
            _filter_interactive_snapshot(capture.aria_text)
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

    def resolve_ref(self, ref_str: str) -> RefEntry | None:
        """Resolve a ref string like 'e1' or '@e1' to a RefEntry."""
        return self._refs.get(ref_str.lstrip("@"))

    def clear_refs(self) -> None:
        """Clear indexed ``@ref`` entries when switching active Tabs."""
        if self._refs:
            logger.debug("Cleared %d active ref(s)", len(self._refs))
        self._refs.clear()

    def cleanup(self) -> None:
        """Clear refs, Tab baselines, and delete the temporary snapshot directory."""
        self.clear_refs()
        self._by_tab.clear()
        if self._dir is not None:
            shutil.rmtree(self._dir, ignore_errors=True)
            logger.info("Cleaned up snapshot directory %s", self._dir)
            self._dir = None

    async def _arm_settler(self, tab: Page) -> TabSettler:
        settler = TabSettler(self._settle_config, clock=self._clock)
        await settler.arm(tab)
        return settler

    async def _capture_body(self, tab: Page) -> _BodyCapture:
        doc_id = await _stamp_doc_id(tab)
        aria_text = await tab.locator("body").aria_snapshot(mode="ai")
        self._refs = _parse_ai_refs(aria_text)
        return _BodyCapture(
            doc_id=doc_id,
            aria_text=aria_text,
            refs=frozenset(self._refs.keys()),
        )

    async def _capture_after_action(
        self,
        tab: Page,
        before: _TabSnapshotState | None,
    ) -> SnapshotOutcome:
        capture = await self._capture_body(tab)
        same_doc = before is not None and before.doc_id == capture.doc_id

        if same_doc and before is not None and capture.aria_text == before.aria_text:
            self._by_tab[tab] = capture.to_state(before.file_path)
            logger.info(
                "Snapshot unchanged (doc=%s, file=%s)",
                capture.doc_id,
                before.file_path,
            )
            return SnapshotOutcome(
                kind="unchanged", content=None, file_path=before.file_path
            )

        file_path = self._write_snapshot_file(capture.aria_text)
        after_state = capture.to_state(file_path)
        self._by_tab[tab] = after_state
        return self._format_changed_outcome(
            after=after_state, before=before, same_doc=same_doc
        )

    def _format_changed_outcome(
        self,
        *,
        after: _TabSnapshotState,
        before: _TabSnapshotState | None,
        same_doc: bool,
    ) -> SnapshotOutcome:
        shared_refs: frozenset[str] = (
            before.refs & after.refs if same_doc and before is not None else frozenset()
        )
        if same_doc and shared_refs and before is not None:
            diff_text = _compute_aria_diff(before.aria_text, after.aria_text)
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

    def _write_snapshot_file(self, content: str) -> str:
        if self._dir is None:
            self._dir = tempfile.mkdtemp(prefix=self._prefix)

        self._counter += 1
        path = os.path.join(self._dir, f"snapshot-{self._counter:04d}.yml")
        with open(path, "w", encoding="utf-8") as f:
            _ = f.write(content)

        logger.debug("Wrote snapshot %s (%d bytes)", path, len(content.encode("utf-8")))
        return path
