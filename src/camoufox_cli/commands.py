"""Command implementations for the daemon."""

from __future__ import annotations

import base64
import io
import json
import logging
from collections.abc import Awaitable
from typing import cast

from humantyping import HumanTyper
from playwright._impl._api_structures import SetCookieParam
from playwright.async_api import Locator, Page
from pydantic import JsonValue, ValidationError

from .models import (
    BackCommand,
    CheckCommand,
    ClickCommand,
    CloseCommand,
    CloseTabCommand,
    Command,
    CookiesCommand,
    CookiesParams,
    ErrorResponse,
    EvalCommand,
    EvalParams,
    FillCommand,
    ForwardCommand,
    HoverCommand,
    OkResponse,
    OpenCommand,
    OpenParams,
    PathParams,
    PdfCommand,
    PressCommand,
    PressParams,
    RefParams,
    RefTextParams,
    ReloadCommand,
    Response,
    ResponseData,
    ScreenshotCommand,
    ScreenshotParams,
    ScrollCommand,
    ScrollDirection,
    ScrollParams,
    SelectCommand,
    SelectParams,
    SnapshotCommand,
    SnapshotParams,
    SwitchCommand,
    SwitchParams,
    TabsCommand,
    TextCommand,
    TextParams,
    TitleCommand,
    TypeCommand,
    UrlCommand,
    WaitCommand,
    WaitParams,
    command_adapter,
)
from .observer import PageObserver
from .protocol import error_response, ok_response
from .session import Session
from .snapshots import PageSnapshotState, SnapshotOutcome
from .types import BrowserLaunchConfig

logger = logging.getLogger(__name__)

# Session-scoped actions executed against a Session.
_SESSION_ACTIONS = frozenset(
    {
        "open",
        "back",
        "forward",
        "reload",
        "url",
        "title",
        "close",
        "snapshot",
        "click",
        "fill",
        "type",
        "select",
        "check",
        "hover",
        "press",
        "text",
        "eval",
        "screenshot",
        "pdf",
        "scroll",
        "wait",
        "tabs",
        "switch",
        "close-tab",
        "cookies",
    }
)

# Actions accepted by the daemon socket. ``install`` is CLI-only and never
# reaches the daemon.
_DAEMON_ACTIONS = _SESSION_ACTIONS | frozenset({"sessions"})

# Mutating interaction and navigation commands wrapped in settle + snapshot.
_OBSERVED_ACTIONS = frozenset(
    {
        "open",
        "back",
        "forward",
        "reload",
        "switch",
        "close-tab",
        "click",
        "fill",
        "type",
        "select",
        "check",
        "hover",
        "press",
        "scroll",
    }
)


def parse_command_model(
    raw: dict[str, object], *, allowed_actions: frozenset[str] = _DAEMON_ACTIONS
) -> Command | ErrorResponse:
    """Validate a raw command dict into a typed ``Command`` or ``ErrorResponse``."""
    cmd_id = str(raw.get("id", "?"))
    action = raw.get("action")
    if action not in allowed_actions:
        return error_response(cmd_id, f"Unknown action: {action}")

    try:
        return command_adapter.validate_python(raw)
    except ValidationError as e:
        return error_response(cmd_id, _format_validation_error(e))


async def execute_command(session: Session, command: Command) -> Response:
    """Execute a validated Session-scoped command against ``session``."""
    try:
        if command.action in _OBSERVED_ACTIONS:
            return await _execute_observed(session, command)
        return await _dispatch(session, command)
    except Exception as e:
        logger.exception(
            "Command %s (%s) failed for session=%s browser=%s",
            command.action,
            command.id,
            session.name,
            session.browser_id,
        )
        return error_response(command.id, str(e))


async def execute(session: Session, raw: dict[str, object]) -> Response:
    """Validate a raw Session-scoped command, dispatch it, and return a response.

    Validation lives here (not at the socket read) so a malformed or unknown
    command becomes a graceful error response instead of crashing the daemon.
    """
    parsed = parse_command_model(raw, allowed_actions=_SESSION_ACTIONS)
    if isinstance(parsed, ErrorResponse):
        return parsed

    return await execute_command(session, parsed)


async def _execute_observed(session: Session, command: Command) -> Response:
    """Run an action with post-action settling and snapshot diffing/capture."""
    logger.info(
        "Executing observed command %s (%s) for session=%s browser=%s",
        command.action,
        command.id,
        session.name,
        session.browser_id,
    )
    page_before: Page | None = session.get_page() if session.has_tabs else None
    before_state: PageSnapshotState | None = (
        session.snapshots.get_state(page_before) if page_before is not None else None
    )

    observer: PageObserver | None = None
    armed_page: Page | None = None
    if page_before is not None:
        observer = PageObserver(session.settle_config)
        await observer.arm(page_before)
        armed_page = page_before

    try:
        response = await _dispatch(session, command)
        if not isinstance(response, OkResponse) or not session.has_tabs:
            return response

        page_after = session.get_page()
        url_after_dispatch = page_after.url

        if observer is None or page_after is not page_before:
            if observer is not None and armed_page is not None:
                await observer.disarm(armed_page)
            observer = PageObserver(session.settle_config)
            await observer.arm(page_after)
            armed_page = page_after
            baseline: PageSnapshotState | None = None
        else:
            baseline = before_state

        _ = await observer.wait_until_settled(page_after)
        await _sync_post_settle_metadata(
            session,
            command,
            response,
            page_after=page_after,
            same_page=page_after is page_before,
            url_after_dispatch=url_after_dispatch,
        )
        outcome = await session.snapshots.capture_after_action(
            page_after, session.refs, baseline
        )
        _attach_snapshot_outcome(response, outcome)
        return response
    finally:
        if observer is not None and armed_page is not None:
            await observer.disarm(armed_page)


async def _sync_post_settle_metadata(
    session: Session,
    command: Command,
    response: OkResponse,
    *,
    page_after: Page,
    same_page: bool,
    url_after_dispatch: str,
) -> None:
    if (
        isinstance(command, ClickCommand)
        and same_page
        and page_after.url != url_after_dispatch
    ):
        session.push_history(page_after.url)

    if isinstance(command, (OpenCommand, BackCommand, ForwardCommand)):
        if response.data is None:
            response.data = ResponseData()
        response.data.url = page_after.url
        response.data.title = await page_after.title()


def _attach_snapshot_outcome(response: OkResponse, outcome: SnapshotOutcome) -> None:
    if response.data is None:
        response.data = ResponseData()

    response.data.snapshot_path = outcome.file_path
    if outcome.kind == "full":
        response.data.snapshot = outcome.content
    elif outcome.kind == "diff":
        response.data.snapshot_diff = outcome.content
    else:
        response.data.snapshot_unchanged = True


def _format_validation_error(e: ValidationError) -> str:
    err = e.errors()[0]
    loc = ".".join(str(p) for p in err["loc"]) or "command"
    return f"Invalid command ({loc}): {err['msg']}"


def _select_handler(session: Session, cmd: Command) -> Awaitable[Response] | None:
    match cmd:
        case OpenCommand():
            return _cmd_open(session, cmd.id, cmd.params)
        case BackCommand():
            return _cmd_back(session, cmd.id)
        case ForwardCommand():
            return _cmd_forward(session, cmd.id)
        case ReloadCommand():
            return _cmd_reload(session, cmd.id)
        case UrlCommand():
            return _cmd_url(session, cmd.id)
        case TitleCommand():
            return _cmd_title(session, cmd.id)
        case CloseCommand():
            return _cmd_close(session, cmd.id)
        case SnapshotCommand():
            return _cmd_snapshot(session, cmd.id, cmd.params)
        case ClickCommand():
            return _cmd_click(session, cmd.id, cmd.params)
        case FillCommand():
            return _cmd_fill(session, cmd.id, cmd.params)
        case TypeCommand():
            return _cmd_type(session, cmd.id, cmd.params)
        case SelectCommand():
            return _cmd_select(session, cmd.id, cmd.params)
        case CheckCommand():
            return _cmd_check(session, cmd.id, cmd.params)
        case HoverCommand():
            return _cmd_hover(session, cmd.id, cmd.params)
        case PressCommand():
            return _cmd_press(session, cmd.id, cmd.params)
        case TextCommand():
            return _cmd_text(session, cmd.id, cmd.params)
        case EvalCommand():
            return _cmd_eval(session, cmd.id, cmd.params)
        case ScreenshotCommand():
            return _cmd_screenshot(session, cmd.id, cmd.params)
        case PdfCommand():
            return _cmd_pdf(session, cmd.id, cmd.params)
        case ScrollCommand():
            return _cmd_scroll(session, cmd.id, cmd.params)
        case WaitCommand():
            return _cmd_wait(session, cmd.id, cmd.params)
        case TabsCommand():
            return _cmd_tabs(session, cmd.id)
        case SwitchCommand():
            return _cmd_switch(session, cmd.id, cmd.params)
        case CloseTabCommand():
            return _cmd_close_tab(session, cmd.id)
        case CookiesCommand():
            return _cmd_cookies(session, cmd.id, cmd.params)
        case _:
            return None


async def _dispatch(session: Session, command: Command) -> Response:
    call = _select_handler(session, command)
    if call is None:
        return error_response(command.id, f"Unknown action: {command.action}")

    return await call


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_ref(session: Session, ref_str: str) -> Locator:
    """Resolve a ref string to an ``aria-ref=`` locator, or raise."""
    entry = session.refs.resolve(ref_str)
    if entry is None:
        raise ValueError(
            f"Ref @{ref_str.lstrip('@')} not found. "
            + "Run 'camoufox-cli snapshot' to refresh refs."
        )
    return session.get_page().locator(f"aria-ref={entry.ref}")


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


async def _cmd_open(session: Session, cmd_id: str, params: OpenParams) -> Response:
    url = params.url
    if not url:
        return error_response(cmd_id, "Missing 'url' parameter")

    config = BrowserLaunchConfig(
        headless=params.headless,
        persistent=params.persistent,
        proxy=params.proxy,
        geoip=params.geoip,
        locale=params.locale,
        clone_from=params.clone_from,
    )
    page = await session.ensure_tab(config=config)
    _ = await page.goto(url, wait_until="domcontentloaded")

    session.push_history(page.url)
    return ok_response(cmd_id, {"url": page.url, "title": await page.title()})


async def _cmd_back(session: Session, cmd_id: str) -> Response:
    url = await session.go_back()
    if url is None:
        return error_response(cmd_id, "No previous page in history")
    page = session.get_page()
    return ok_response(cmd_id, {"url": page.url, "title": await page.title()})


async def _cmd_forward(session: Session, cmd_id: str) -> Response:
    url = await session.go_forward()
    if url is None:
        return error_response(cmd_id, "No next page in history")
    page = session.get_page()
    return ok_response(cmd_id, {"url": page.url, "title": await page.title()})


async def _cmd_reload(session: Session, cmd_id: str) -> Response:
    page = session.get_page()
    _ = await page.goto(page.url, wait_until="domcontentloaded")
    return ok_response(cmd_id)


async def _cmd_url(session: Session, cmd_id: str) -> Response:
    return ok_response(cmd_id, {"url": session.get_page().url})


async def _cmd_title(session: Session, cmd_id: str) -> Response:
    return ok_response(cmd_id, {"title": await session.get_page().title()})


async def _cmd_close(session: Session, cmd_id: str) -> Response:
    await session.close()
    return ok_response(cmd_id, {"closed": True})


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


async def _cmd_snapshot(
    session: Session, cmd_id: str, params: SnapshotParams
) -> Response:
    page = session.get_page()
    outcome = await session.snapshots.capture_explicit(
        page,
        session.refs,
        selector=params.selector,
        interactive=params.interactive,
    )
    return ok_response(
        cmd_id,
        ResponseData(snapshot=outcome.content, snapshot_path=outcome.file_path),
    )


# ---------------------------------------------------------------------------
# Interaction
# ---------------------------------------------------------------------------


async def _cmd_click(session: Session, cmd_id: str, params: RefParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    locator = _resolve_ref(session, params.ref)
    page = session.get_page()
    url_before = page.url

    # Issue real trusted click (force=True bypasses the actionability check, so
    # sticky headers/overlays intercepting pointer events no longer time it out).
    # A real click fires onclick/JS/SPA/hash handlers AND performs default
    # navigation for plain links, unlike the old page.goto() path which skipped
    # handlers and broke JS/hash/SPA links. Camoufox still silently drops
    # target="_blank" clicks, so those are navigated explicitly via page.goto().
    blank_href = cast(
        "str | None",
        await locator.evaluate(
            "el => { const a = el.closest('a'); "
            + "return a && a.target === '_blank' ? a.href : null; }"
        ),
    )
    if blank_href:
        _ = await page.goto(blank_href, wait_until="domcontentloaded")
    else:
        await locator.click(force=True)

    url_after = page.url
    if url_after != url_before:
        session.push_history(url_after)
    return ok_response(cmd_id)


async def _cmd_fill(session: Session, cmd_id: str, params: RefTextParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    locator = _resolve_ref(session, params.ref)
    if not params.humanize:
        await locator.fill(params.text)
    else:
        await locator.fill("")  # clear first — matches fill's clear-then-type contract
        if params.text:
            await HumanTyper(wpm=params.wpm).type(locator, params.text)
    return ok_response(cmd_id)


async def _cmd_type(session: Session, cmd_id: str, params: RefTextParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    locator = _resolve_ref(session, params.ref)
    if not params.humanize:
        await locator.press_sequentially(params.text)
    elif params.text:
        await HumanTyper(wpm=params.wpm).type(locator, params.text)
    return ok_response(cmd_id)


async def _cmd_select(session: Session, cmd_id: str, params: SelectParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    _ = await _resolve_ref(session, params.ref).select_option(label=params.value)
    return ok_response(cmd_id)


async def _cmd_check(session: Session, cmd_id: str, params: RefParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    locator = _resolve_ref(session, params.ref)
    if await locator.is_checked():
        await locator.uncheck(force=True)
    else:
        await locator.check(force=True)
    return ok_response(cmd_id)


async def _cmd_hover(session: Session, cmd_id: str, params: RefParams) -> Response:
    if not params.ref:
        return error_response(cmd_id, "Missing 'ref' parameter")
    await _resolve_ref(session, params.ref).hover(force=True)
    return ok_response(cmd_id)


async def _cmd_press(session: Session, cmd_id: str, params: PressParams) -> Response:
    if not params.key:
        return error_response(cmd_id, "Missing 'key' parameter")
    await session.get_page().keyboard.press(params.key)
    return ok_response(cmd_id)


# ---------------------------------------------------------------------------
# Data extraction
# ---------------------------------------------------------------------------


async def _cmd_text(session: Session, cmd_id: str, params: TextParams) -> Response:
    target = params.target
    if not target:
        return error_response(cmd_id, "Missing 'target' parameter")

    if target.startswith("@"):
        text = await _resolve_ref(session, target).text_content() or ""
    else:
        text = await session.get_page().locator(target).text_content() or ""

    return ok_response(cmd_id, {"text": text})


async def _cmd_eval(session: Session, cmd_id: str, params: EvalParams) -> Response:
    if not params.expression:
        return error_response(cmd_id, "Missing 'expression' parameter")
    result = cast("JsonValue", await session.get_page().evaluate(params.expression))
    return ok_response(cmd_id, {"result": result})


async def _cmd_screenshot(
    session: Session, cmd_id: str, params: ScreenshotParams
) -> Response:
    page = session.get_page()
    if params.path:
        _ = await page.screenshot(path=params.path, full_page=params.full_page)
        return ok_response(cmd_id, {"path": params.path})

    buf = await page.screenshot(full_page=params.full_page)
    b64 = base64.b64encode(buf).decode("ascii")
    return ok_response(cmd_id, {"base64": b64})


async def _cmd_pdf(session: Session, cmd_id: str, params: PathParams) -> Response:
    if not params.path:
        return error_response(cmd_id, "Missing 'path' parameter")

    page = session.get_page()
    buf = await page.screenshot(full_page=True)

    from PIL import Image

    img = Image.open(io.BytesIO(buf))
    if img.mode == "RGBA":
        img = img.convert("RGB")
    img.save(params.path, "PDF", resolution=72.0)

    return ok_response(cmd_id, {"path": params.path})


# ---------------------------------------------------------------------------
# Scroll & Wait
# ---------------------------------------------------------------------------


async def _cmd_scroll(session: Session, cmd_id: str, params: ScrollParams) -> Response:
    d = params.direction
    if d in (ScrollDirection.up, ScrollDirection.down):
        delta = -params.amount if d == ScrollDirection.up else params.amount
        await session.get_page().evaluate(f"window.scrollBy(0, {delta})")
    else:
        delta = -params.amount if d == ScrollDirection.left else params.amount
        await session.get_page().evaluate(f"window.scrollBy({delta}, 0)")
    return ok_response(cmd_id)


async def _cmd_wait(session: Session, cmd_id: str, params: WaitParams) -> Response:
    page = session.get_page()

    if params.ms is not None:
        await page.wait_for_timeout(params.ms)
    elif params.ref:
        _ = await _resolve_ref(session, params.ref).wait_for()
    elif params.selector:
        _ = await page.wait_for_selector(params.selector)
    elif params.url:
        await page.wait_for_url(params.url)
    else:
        return error_response(
            cmd_id, "wait requires ms, ref, selector, or url parameter"
        )

    return ok_response(cmd_id)


# ---------------------------------------------------------------------------
# Tab management
# ---------------------------------------------------------------------------


async def _cmd_tabs(session: Session, cmd_id: str) -> Response:
    return ok_response(cmd_id, {"tabs": await session.get_tabs()})


async def _cmd_switch(session: Session, cmd_id: str, params: SwitchParams) -> Response:
    _ = await session.switch_to_tab(params.index)
    return ok_response(cmd_id, {"tabs": await session.get_tabs()})


async def _cmd_close_tab(session: Session, cmd_id: str) -> Response:
    has_survivor = await session.close_current_tab()
    if not has_survivor:
        return ok_response(cmd_id, {"closed": True})
    return ok_response(cmd_id, {"tabs": await session.get_tabs()})


# ---------------------------------------------------------------------------
# Cookies
# ---------------------------------------------------------------------------


async def _cmd_cookies(
    session: Session, cmd_id: str, params: CookiesParams
) -> Response:
    ctx = session.get_context()
    op = params.op

    if op == "list":
        cookies = await ctx.cookies()
        return ok_response(cmd_id, {"cookies": cookies})

    if op == "export":
        if not params.path:
            return error_response(cmd_id, "Missing 'path' parameter for export")
        cookies = await ctx.cookies()
        with open(params.path, "w") as f:
            json.dump(cookies, f, indent=2)
        return ok_response(cmd_id, {"path": params.path, "count": len(cookies)})

    if not params.path:
        return error_response(cmd_id, "Missing 'path' parameter for import")
    with open(params.path) as f:
        loaded = cast("JsonValue", json.load(f))
    if not isinstance(loaded, list):
        return error_response(cmd_id, "Cookie import file must contain a JSON array")
    await ctx.add_cookies(cast("list[SetCookieParam]", loaded))
    return ok_response(cmd_id, {"count": len(loaded)})
