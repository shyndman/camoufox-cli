"""Ref registry: indexes Playwright AI snapshot refs (@e1, @e2) for lookup."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RefEntry:
    """Metadata for a single ref extracted from an ``aria_snapshot(mode="ai")``."""

    ref: str  # e.g. "e1"
    role: str  # e.g. "link"
    name: str  # e.g. "About"
    nth: int = 0  # index among duplicate role+name entries


# Roles considered "interactive" for snapshot -i
INTERACTIVE_ROLES = frozenset(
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


def filter_interactive_snapshot(ai_aria_text: str) -> str:
    """Filter an ``aria_snapshot(mode="ai")`` string to interactive role lines."""
    filtered: list[str] = []

    for line in ai_aria_text.splitlines():
        match = _AI_ARIA_LINE_RE.match(line)
        if match and match.group("role") in INTERACTIVE_ROLES:
            filtered.append(line)

    return "\n".join(filtered)


class RefRegistry:
    """Tracks ref IDs parsed from the latest Playwright AI snapshot."""

    def __init__(self) -> None:
        self._entries: dict[str, RefEntry] = {}

    def load_from_ai_snapshot(self, ai_aria_text: str) -> frozenset[str]:
        """Parse ``[ref=eN]`` entries from ``aria_snapshot(mode="ai")`` output."""
        self._entries.clear()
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

            self._entries[ref] = RefEntry(ref=ref, role=role, name=name, nth=nth)

        logger.debug("Indexed %d refs from AI snapshot", len(self._entries))
        return frozenset(self._entries.keys())

    def resolve(self, ref_str: str) -> RefEntry | None:
        """Resolve a ref string like 'e1' or '@e1' to a RefEntry."""
        ref = ref_str.lstrip("@")
        return self._entries.get(ref)

    def clear(self) -> None:
        """Remove all stored ref entries."""
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)
