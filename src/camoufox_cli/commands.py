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
from playwright.async_api import Locator
from pydantic import JsonValue

from . import protocol
from .launch_config import LaunchConfigConflictError
from .observation import SettledTab
from .protocol import (
    CookiesParams,
    ErrorResponse,
    EvalParams,
    OkResponse,
    OpenParams,
    PathParams,
    PressParams,
    RefParams,
    RefTextParams,
    Response,
    ResponseData,
    ScreenshotParams,
    ScrollDirection,
    ScrollParams,
    SelectParams,
    SessionCommand,
    SnapshotParams,
    SwitchParams,
    TextParams,
    WaitParams,
    decode_session_command,
    error_response,
    ok_response,
)
from .session import Session

logger = logging.getLogger(__name__)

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


async def execute_command(session: Session, command: SessionCommand) -> Response:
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
    """Validate a raw Session-scoped command, dispatch it, and return a response."""
    parsed = decode_session_command(raw)
    if isinstance(parsed, ErrorResponse):
        return parsed

    return await execute_command(session, parsed)


async def _execute_observed(session: Session, command: SessionCommand) -> Response:
    """Run an action with post-action settling and snapshot diffing/capture."""
    logger.info(
        "Executing observed command %s (%s) for session=%s browser=%s",
        command.action,
        command.id,
        session.name,
        session.browser_id,
    )
    observation = await session.observe_action(
        lambda: _dispatch(session, command),
        should_observe=lambda resp: isinstance(resp, OkResponse),
    )
    response = observation.value
    if not isinstance(response, OkResponse) or observation.settled is None:
        return response

    await _apply_post_settle_updates(session, command, response, observation.settled)
    return response


async def _apply_post_settle_updates(
    session: Session,
    command: SessionCommand,
    response: OkResponse,
    settled: SettledTab,
) -> None:
    if isinstance(command, protocol.OpenCommand) or (
        isinstance(command, protocol.ClickCommand) and settled.url_changed
    ):
        logger.debug(
            "Recording navigation history %s after %s (session=%s browser=%s)",
            settled.url,
            command.action,
            session.name,
            session.browser_id,
        )
        session.push_history(settled.url)

    if response.data is None:
        response.data = ResponseData()

    if isinstance(
        command,
        (protocol.OpenCommand, protocol.BackCommand, protocol.ForwardCommand),
    ):
        response.data.url = settled.url
        response.data.title = await settled.tab.title()

    outcome = settled.snapshot
    response.data.snapshot_path = outcome.file_path
    if outcome.kind == "full":
        response.data.snapshot = outcome.content
    elif outcome.kind == "diff":
        response.data.snapshot_diff = outcome.content
    else:
        response.data.snapshot_unchanged = True


def _select_handler(session: Session, cmd: SessionCommand) -> Awaitable[Response]:
    match cmd:
        case protocol.OpenCommand():
            return _cmd_open(session, cmd.id, cmd.params)
        case protocol.BackCommand():
            return _cmd_back(session, cmd.id)
        case protocol.ForwardCommand():
            return _cmd_forward(session, cmd.id)
        case protocol.ReloadCommand():
            return _cmd_reload(session, cmd.id)
        case protocol.UrlCommand():
            return _cmd_url(session, cmd.id)
        case protocol.TitleCommand():
            return _cmd_title(session, cmd.id)
        case protocol.CloseCommand():
            return _cmd_close(session, cmd.id)
        case protocol.SnapshotCommand():
            return _cmd_snapshot(session, cmd.id, cmd.params)
        case protocol.ClickCommand():
            return _cmd_click(session, cmd.id, cmd.params)
        case protocol.FillCommand():
            return _cmd_fill(session, cmd.id, cmd.params)
        case protocol.TypeCommand():
            return _cmd_type(session, cmd.id, cmd.params)
        case protocol.SelectCommand():
            return _cmd_select(session, cmd.id, cmd.params)
        case protocol.CheckCommand():
            return _cmd_check(session, cmd.id, cmd.params)
        case protocol.HoverCommand():
            return _cmd_hover(session, cmd.id, cmd.params)
        case protocol.PressCommand():
            return _cmd_press(session, cmd.id, cmd.params)
        case protocol.TextCommand():
            return _cmd_text(session, cmd.id, cmd.params)
        case protocol.EvalCommand():
            return _cmd_eval(session, cmd.id, cmd.params)
        case protocol.ScreenshotCommand():
            return _cmd_screenshot(session, cmd.id, cmd.params)
        case protocol.PdfCommand():
            return _cmd_pdf(session, cmd.id, cmd.params)
        case protocol.ScrollCommand():
            return _cmd_scroll(session, cmd.id, cmd.params)
        case protocol.WaitCommand():
            return _cmd_wait(session, cmd.id, cmd.params)
        case protocol.TabsCommand():
            return _cmd_tabs(session, cmd.id)
        case protocol.SwitchCommand():
            return _cmd_switch(session, cmd.id, cmd.params)
        case protocol.CloseTabCommand():
            return _cmd_close_tab(session, cmd.id)
        case protocol.CookiesCommand():
            return _cmd_cookies(session, cmd.id, cmd.params)


async def _dispatch(session: Session, command: SessionCommand) -> Response:
    return await _select_handler(session, command)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_ref(session: Session, ref_str: str) -> Locator:
    """Resolve a ref string to an ``aria-ref=`` locator, or raise."""
    entry = session.resolve_ref(ref_str)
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
    try:
        page = await session.ensure_tab(config=params.launch_config())
    except LaunchConfigConflictError as e:
        return error_response(cmd_id, str(e))

    _ = await page.goto(params.url, wait_until="domcontentloaded")
    return ok_response(cmd_id)


async def _cmd_back(session: Session, cmd_id: str) -> Response:
    url = await session.go_back()
    if url is None:
        return error_response(cmd_id, "No previous page in history")
    return ok_response(cmd_id)


async def _cmd_forward(session: Session, cmd_id: str) -> Response:
    url = await session.go_forward()
    if url is None:
        return error_response(cmd_id, "No next page in history")
    return ok_response(cmd_id)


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
    outcome = await session.capture_snapshot(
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
    locator = _resolve_ref(session, params.ref)
    page = session.get_page()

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

    return ok_response(cmd_id)


async def _cmd_fill(session: Session, cmd_id: str, params: RefTextParams) -> Response:
    locator = _resolve_ref(session, params.ref)
    if not params.humanize:
        await locator.fill(params.text)
    else:
        await locator.fill("")  # clear first — matches fill's clear-then-type contract
        if params.text:
            await HumanTyper(wpm=params.wpm).type(locator, params.text)
    return ok_response(cmd_id)


async def _cmd_type(session: Session, cmd_id: str, params: RefTextParams) -> Response:
    locator = _resolve_ref(session, params.ref)
    if not params.humanize:
        await locator.press_sequentially(params.text)
    elif params.text:
        await HumanTyper(wpm=params.wpm).type(locator, params.text)
    return ok_response(cmd_id)


async def _cmd_select(session: Session, cmd_id: str, params: SelectParams) -> Response:
    _ = await _resolve_ref(session, params.ref).select_option(label=params.value)
    return ok_response(cmd_id)


async def _cmd_check(session: Session, cmd_id: str, params: RefParams) -> Response:
    locator = _resolve_ref(session, params.ref)
    if await locator.is_checked():
        await locator.uncheck(force=True)
    else:
        await locator.check(force=True)
    return ok_response(cmd_id)


async def _cmd_hover(session: Session, cmd_id: str, params: RefParams) -> Response:
    await _resolve_ref(session, params.ref).hover(force=True)
    return ok_response(cmd_id)


async def _cmd_press(session: Session, cmd_id: str, params: PressParams) -> Response:
    await session.get_page().keyboard.press(params.key)
    return ok_response(cmd_id)


# ---------------------------------------------------------------------------
# Data extraction
# ---------------------------------------------------------------------------


async def _cmd_text(session: Session, cmd_id: str, params: TextParams) -> Response:
    target = params.target
    if target.startswith("@"):
        text = await _resolve_ref(session, target).text_content() or ""
    else:
        text = await session.get_page().locator(target).text_content() or ""

    return ok_response(cmd_id, {"text": text})


async def _cmd_eval(session: Session, cmd_id: str, params: EvalParams) -> Response:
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
    elif params.ref is not None:
        _ = await _resolve_ref(session, params.ref).wait_for()
    elif params.selector is not None:
        _ = await page.wait_for_selector(params.selector)
    else:
        assert params.url is not None
        await page.wait_for_url(params.url)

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

    assert params.path is not None

    if op == "export":
        cookies = await ctx.cookies()
        with open(params.path, "w") as f:
            json.dump(cookies, f, indent=2)
        return ok_response(cmd_id, {"path": params.path, "count": len(cookies)})

    with open(params.path) as f:
        loaded = cast("JsonValue", json.load(f))
    if not isinstance(loaded, list):
        return error_response(cmd_id, "Cookie import file must contain a JSON array")
    await ctx.add_cookies(cast("list[SetCookieParam]", loaded))
    return ok_response(cmd_id, {"count": len(loaded)})
