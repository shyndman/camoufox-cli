"""Post-action page settle observer using Playwright events and DOM mutations."""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, TypeVar, cast

from playwright.async_api import (
    Error as PlaywrightError,
)
from playwright.async_api import (
    Frame,
    Page,
    Request,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

logger = logging.getLogger(__name__)

DETECTION_WINDOW_MS: int = 250
QUIET_WINDOW_MS: int = 1000
MAX_WAIT_MS: int = 10_000
POLL_INTERVAL_MS: int = 50
TRACKED_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"document", "xhr", "fetch", "script", "stylesheet"}
)
DOC_ID_SYMBOL_KEY: str = "camoufox.docId"
MUTATION_STATE_SYMBOL_KEY: str = "camoufox.mutationState"

_STAMP_DOC_ID_JS = """([key, freshId]) => {
    const sym = Symbol.for(key);
    if (!globalThis[sym]) {
        globalThis[sym] = freshId;
    }
    return globalThis[sym];
}"""

_INSTALL_OBSERVER_JS = """(key) => {
    const sym = Symbol.for(key);
    const prev = globalThis[sym];
    if (prev && prev.observer) {
        prev.observer.disconnect();
    }
    const state = { count: 0, lastAt: 0, observer: null };
    const root = document.documentElement || document;
    if (root) {
        const observer = new MutationObserver(() => {
            state.count += 1;
            state.lastAt = performance.now();
        });
        observer.observe(root, {
            childList: true,
            subtree: true,
            attributes: true,
            characterData: true,
        });
        state.observer = observer;
    }
    globalThis[sym] = state;
}"""

_READ_MUTATION_JS = """(key) => {
    const state = globalThis[Symbol.for(key)];
    if (!state) {
        return null;
    }
    const elapsed = performance.now() - state.lastAt;
    const idleMs = state.lastAt > 0 ? Math.max(0, elapsed) : -1;
    return { count: state.count, idleMs };
}"""

_DISARM_OBSERVER_JS = """(key) => {
    const sym = Symbol.for(key);
    const state = globalThis[sym];
    if (state && state.observer) {
        state.observer.disconnect();
    }
    delete globalThis[sym];
}"""


@dataclass(frozen=True)
class SettleConfig:
    """Timing configuration for post-action page settling."""

    detection_ms: int = DETECTION_WINDOW_MS
    quiet_ms: int = QUIET_WINDOW_MS
    max_wait_ms: int = MAX_WAIT_MS
    poll_ms: int = POLL_INTERVAL_MS


DEFAULT_SETTLE_CONFIG = SettleConfig()


@dataclass(frozen=True)
class SettleResult:
    """Summary of what happened while waiting for the page to settle."""

    had_activity: bool
    navigated: bool
    hit_cap: bool
    elapsed_ms: int
    mutation_count: int
    request_count: int


_T = TypeVar("_T")


class _MutationProbe(TypedDict):
    count: int
    idleMs: float


async def get_or_stamp_doc_id(page: Page) -> str:
    """Return the current document's Symbol-backed ID, stamping one if absent."""
    fresh_id = uuid.uuid4().hex
    return cast(
        "str", await page.evaluate(_STAMP_DOC_ID_JS, [DOC_ID_SYMBOL_KEY, fresh_id])
    )


def _is_context_reset_error(exc: PlaywrightError) -> bool:
    msg = str(exc).lower()
    return "context" in msg or "navigat" in msg or "destroyed" in msg


class PageObserver:
    """Monitors navigation, tracked network requests, and DOM mutations."""

    def __init__(self, config: SettleConfig = DEFAULT_SETTLE_CONFIG) -> None:
        self._config: SettleConfig = config
        self._page: Page | None = None
        self._pending_requests: set[Request] = set()
        self._had_activity: bool = False
        self._navigated: bool = False
        self._nav_pending: bool = False
        self._mutation_count: int = 0
        self._request_count: int = 0
        self._last_activity_at: float = 0.0
        self._last_seen_mutations: int = 0

    async def arm(self, page: Page) -> None:
        """Attach Playwright event listeners and an isolated DOM MutationObserver."""
        self._page = page
        self._pending_requests.clear()
        self._had_activity = False
        self._navigated = False
        self._nav_pending = False
        self._mutation_count = 0
        self._request_count = 0
        self._last_activity_at = time.monotonic()
        self._last_seen_mutations = 0

        page.on("request", self._on_request)
        page.on("requestfinished", self._on_request_done)
        page.on("requestfailed", self._on_request_done)
        page.on("framenavigated", self._on_frame_navigated)

        await self._install_mutation_observer(page)
        logger.debug("Armed page observer on %s", page.url)

    async def wait_until_settled(self, page: Page) -> SettleResult:
        """Wait for any post-action navigation, network, or DOM activity to settle."""
        start = time.monotonic()

        if not await self._detect_initial_activity(page, start):
            elapsed_ms = round((time.monotonic() - start) * 1000)
            return self._finish_result(elapsed_ms=elapsed_ms, hit_cap=False)

        hit_cap = await self._wait_for_quiescence(page, start)
        elapsed_ms = round((time.monotonic() - start) * 1000)
        return self._finish_result(elapsed_ms=elapsed_ms, hit_cap=hit_cap)

    async def disarm(self, page: Page) -> None:
        """Remove Playwright listeners and disconnect the JS MutationObserver."""
        page.remove_listener("request", self._on_request)
        page.remove_listener("requestfinished", self._on_request_done)
        page.remove_listener("requestfailed", self._on_request_done)
        page.remove_listener("framenavigated", self._on_frame_navigated)

        with contextlib.suppress(PlaywrightError):
            _ = cast(
                "None",
                await page.evaluate(_DISARM_OBSERVER_JS, MUTATION_STATE_SYMBOL_KEY),
            )

        self._pending_requests.clear()
        self._page = None
        logger.debug("Disarmed page observer")

    def _finish_result(self, *, elapsed_ms: int, hit_cap: bool) -> SettleResult:
        result = SettleResult(
            had_activity=self._had_activity,
            navigated=self._navigated,
            hit_cap=hit_cap,
            elapsed_ms=elapsed_ms,
            mutation_count=self._mutation_count,
            request_count=self._request_count,
        )
        logger.info(
            "Settled in %dms (activity=%s, navigated=%s, requests=%d, "
            + "mutations=%d, cap=%s)",
            result.elapsed_ms,
            result.had_activity,
            result.navigated,
            result.request_count,
            result.mutation_count,
            result.hit_cap,
        )
        return result

    async def _detect_initial_activity(self, page: Page, start: float) -> bool:
        deadline = start + self._config.detection_ms / 1000.0
        return await self._poll_until(
            page,
            start,
            deadline,
            lambda: bool(
                self._had_activity or self._pending_requests or self._nav_pending
            ),
        )

    async def _wait_for_quiescence(self, page: Page, start: float) -> bool:
        deadline = start + self._config.max_wait_ms / 1000.0
        quiet_s = self._config.quiet_ms / 1000.0
        settled = await self._poll_until(
            page,
            start,
            deadline,
            lambda: (
                not self._pending_requests
                and not self._nav_pending
                and (time.monotonic() - self._last_activity_at) >= quiet_s
            ),
        )
        return not settled

    async def _poll_until(
        self,
        page: Page,
        start: float,
        deadline: float,
        is_done: Callable[[], bool],
    ) -> bool:
        while True:
            await self._drain_navigation(page, start)
            await self._sync_mutations(page)

            if is_done():
                return True

            remaining_ms = round((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                return False

            await page.wait_for_timeout(min(self._config.poll_ms, remaining_ms))

    async def _drain_navigation(self, page: Page, start: float) -> None:
        if not self._nav_pending:
            return

        elapsed_ms = round((time.monotonic() - start) * 1000)
        remaining_ms = max(1, self._config.max_wait_ms - elapsed_ms)

        try:
            await page.wait_for_load_state("domcontentloaded", timeout=remaining_ms)
        except PlaywrightTimeoutError:
            logger.debug(
                "Timed out waiting for domcontentloaded after %dms", remaining_ms
            )
        finally:
            self._nav_pending = False

        await self._install_mutation_observer(page)
        self._last_seen_mutations = 0
        self._last_activity_at = time.monotonic()

    async def _sync_mutations(self, page: Page) -> None:
        probe = await self._read_mutation_state(page)
        if probe is None:
            if not self._nav_pending:
                await self._install_mutation_observer(page)
                self._last_seen_mutations = 0
            return

        count = probe["count"]
        if count <= self._last_seen_mutations:
            return

        delta = count - self._last_seen_mutations
        self._last_seen_mutations = count
        self._mutation_count += delta
        self._had_activity = True

        idle_s = max(0.0, probe["idleMs"]) / 1000.0
        self._last_activity_at = max(self._last_activity_at, time.monotonic() - idle_s)

    async def _install_mutation_observer(self, page: Page) -> None:
        _ = await self._eval_mutation_js(page, _INSTALL_OBSERVER_JS, None)

    async def _read_mutation_state(self, page: Page) -> _MutationProbe | None:
        return await self._eval_mutation_js(
            page, _READ_MUTATION_JS, cast("_MutationProbe | None", None)
        )

    async def _eval_mutation_js(self, page: Page, script: str, fallback: _T) -> _T:
        try:
            return cast("_T", await page.evaluate(script, MUTATION_STATE_SYMBOL_KEY))
        except PlaywrightError as exc:
            if _is_context_reset_error(exc):
                logger.debug("Inferred navigation from execution context reset")
                self._mark_navigation()
                return fallback
            raise

    def _mark_navigation(self) -> None:
        self._navigated = True
        self._nav_pending = True
        self._had_activity = True
        self._last_activity_at = time.monotonic()

    def _on_request(self, request: Request) -> None:
        is_nav = request.is_navigation_request()
        if not is_nav and request.resource_type not in TRACKED_RESOURCE_TYPES:
            return

        self._pending_requests.add(request)
        self._request_count += 1
        self._had_activity = True
        self._last_activity_at = time.monotonic()

        if is_nav and self._page is not None and request.frame == self._page.main_frame:
            self._navigated = True
            self._nav_pending = True

    def _on_request_done(self, request: Request) -> None:
        if request in self._pending_requests:
            self._pending_requests.discard(request)
            self._last_activity_at = time.monotonic()

    def _on_frame_navigated(self, frame: Frame) -> None:
        if self._page is not None and frame == self._page.main_frame:
            self._mark_navigation()
