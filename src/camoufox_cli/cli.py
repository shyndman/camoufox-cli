"""CLI client (Typer): resolves flags, starts the daemon if needed, sends commands."""

from __future__ import annotations

import functools
import importlib.metadata
import json
import logging
import sys
import time
from collections.abc import Callable
from typing import Annotated, NoReturn, cast

import typer
from pydantic import ValidationError

from . import operations as ops
from .protocol import (
    BackCommand,
    CheckCommand,
    ClickCommand,
    CloseCommand,
    CloseTabCommand,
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
    SessionCommand,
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
)
from .types import (
    DEFAULT_IDLE_TIMEOUT,
    DEFAULT_RUNTIME_DIR,
    Flags,
    Tab,
)

PACKAGE_NAME = "camoufox-cli"
CLI_CONNECT_MAX_ATTEMPTS: int = 5
CLI_CONNECT_RETRY_DELAY_S: float = 0.2

logger = logging.getLogger(__name__)

app = typer.Typer(no_args_is_help=True)


def _version_callback(value: bool) -> None:
    """Print the installed package version and exit when --version is passed."""
    if not value:
        return

    version = importlib.metadata.version(PACKAGE_NAME)
    logger.debug("Resolved CLI version v%s for %s", version, PACKAGE_NAME)

    typer.echo(f"v{version}")
    raise typer.Exit()


def _format_validation_error(exc: ValidationError) -> str:
    """Extract a clean single-line CLI error message from a ValidationError."""
    err = exc.errors()[0]
    msg = err["msg"].removeprefix("Value error, ")
    loc = ".".join(str(part) for part in err["loc"])
    return f"{loc}: {msg}" if loc else msg


def _fail_validation(exc: ValidationError | ValueError) -> NoReturn:
    """Log a warning, print ``Error: ...`` to stderr, and exit with code 1."""
    message = (
        _format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
    )
    logger.warning("Rejected invalid CLI arguments: %s", message)
    print(f"Error: {message}", file=sys.stderr)
    raise typer.Exit(1) from exc


class _CommandRegistrar:
    """Register a Typer subcommand with clean Pydantic ``ValidationError`` handling."""

    def __init__(self, target: typer.Typer, *, name: str | None = None) -> None:
        self._target: typer.Typer = target
        self._name: str | None = name

    def __call__[**P](self, fn: Callable[P, None]) -> Callable[P, None]:
        @functools.wraps(fn)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
            try:
                fn(*args, **kwargs)
            except ValidationError as exc:
                _fail_validation(exc)

        return self._target.command(name=self._name)(wrapper)


def _command(target: typer.Typer, *, name: str | None = None) -> _CommandRegistrar:
    """Decorator registering a subcommand on ``target`` with validation handling."""
    return _CommandRegistrar(target, name=name)


@app.callback()
def global_options(
    ctx: typer.Context,
    session: Annotated[
        str | None,
        typer.Option(
            "--session", help="Session name; isolates Tabs, refs, and history."
        ),
    ] = None,
    share: Annotated[
        str | None,
        typer.Option(
            "--share",
            help=(
                "Shared Browser name to attach this Tenant Session to "
                "(requires --session)."
            ),
        ),
    ] = None,
    runtime_dir: Annotated[
        str,
        typer.Option(
            "--runtime-dir",
            help="Directory for daemon socket, pid, lock, and log files.",
        ),
    ] = DEFAULT_RUNTIME_DIR,
    headed: Annotated[
        bool,
        typer.Option("--headed", help="Run the browser with a visible window."),
    ] = False,
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            min=1,
            help="Session idle timeout in seconds before closing its Browser.",
        ),
    ] = DEFAULT_IDLE_TIMEOUT,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print raw JSON instead of formatted output."),
    ] = False,
    persistent: Annotated[
        bool,
        typer.Option(
            "--persistent",
            help="Reuse a fixed identity and profile under ~/.camoufox-cli/profiles.",
        ),
    ] = False,
    user_data_dir: Annotated[
        str | None,
        typer.Option(
            "--user-data-dir", help="Explicit profile dir; overrides --persistent."
        ),
    ] = None,
    proxy: Annotated[
        str | None,
        typer.Option("--proxy", help="Proxy URL passed to the browser."),
    ] = None,
    geoip: Annotated[
        bool,
        typer.Option(
            " /--no-geoip",
            help="Spoof geolocation from the proxy's GeoIP; --no-geoip disables it.",
        ),
    ] = True,
    locale: Annotated[
        str | None,
        typer.Option("--locale", help="Browser locale, e.g. en-US."),
    ] = None,
    clone_from: Annotated[
        str | None,
        typer.Option(
            "--clone-from",
            help=(
                "Seed an ephemeral session from a persistent profile; "
                "discarded on close."
            ),
        ),
    ] = None,
    _version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Anti-detect browser CLI & Skills for AI agents, powered by Camoufox.

    Delegates cross-flag validation and profile path resolution to ``Flags``
    so option ordering on the command line never changes validation behavior.
    """
    try:
        ctx.obj = Flags.from_cli_options(
            session=session,
            share=share,
            runtime_dir=runtime_dir,
            headed=headed,
            timeout=timeout,
            json_output=json_output,
            persistent=persistent,
            user_data_dir=user_data_dir,
            proxy=proxy,
            geoip=geoip,
            locale=locale,
            clone_from=clone_from,
            resolve_profile_path=ops.get_profile_path,
        )
    except (ValidationError, ValueError) as e:
        _fail_validation(e)


def _abort_on_response_error(e: ops.ResponseError) -> NoReturn:
    """Fail immediately when the daemon reply fails after command delivery."""
    # Command was already delivered; the daemon may have executed it.
    # Retrying would re-run a possibly non-idempotent action.
    print(
        f"Error: command sent but reply failed ({e}); "
        + "not retrying to avoid re-running the action.",
        file=sys.stderr,
    )
    raise typer.Exit(1) from e


def _run(ctx: typer.Context, command: SessionCommand) -> None:
    """Attach routing metadata from ``Flags``, ensure the daemon, and send a command."""
    f = cast(Flags, ctx.obj)
    cmd = command.model_copy(update={"session": f.session, "share": f.share})
    ops.ensure_daemon(f.runtime_dir)
    sock = ops.get_socket_path(f.runtime_dir)
    last_err = ""
    for attempt in range(CLI_CONNECT_MAX_ATTEMPTS):
        try:
            response = ops.send_command(sock, cmd)
            print_response(response, f.json_output)
            return
        except ops.ResponseError as e:
            _abort_on_response_error(e)
        except Exception as e:
            last_err = str(e)
            if attempt < CLI_CONNECT_MAX_ATTEMPTS - 1:
                time.sleep(CLI_CONNECT_RETRY_DELAY_S * (attempt + 1))
                ops.ensure_daemon(f.runtime_dir)
    print(
        f"Error: Failed to connect to daemon after {CLI_CONNECT_MAX_ATTEMPTS} "
        + f"attempts: {last_err}",
        file=sys.stderr,
    )
    raise typer.Exit(1)


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------


@_command(app, name="open")
def open_(
    ctx: typer.Context,
    url: Annotated[str, typer.Argument(help="URL to navigate to.")],
) -> None:
    """Open a URL, launching the browser if needed."""
    f = cast(Flags, ctx.obj)
    _run(
        ctx,
        OpenCommand(
            id="r1",
            params=OpenParams(
                url=url,
                headless=False if f.headed else None,
                timeout=f.timeout,
                persistent=f.persistent,
                proxy=f.proxy,
                geoip=False if not f.geoip else None,
                locale=f.locale,
                clone_from=f.clone_from,
            ),
        ),
    )


@_command(app)
def back(ctx: typer.Context) -> None:
    """Go back in history."""
    _run(ctx, BackCommand(id="r1"))


@_command(app)
def forward(ctx: typer.Context) -> None:
    """Go forward in history."""
    _run(ctx, ForwardCommand(id="r1"))


@_command(app)
def reload(ctx: typer.Context) -> None:
    """Reload the current page."""
    _run(ctx, ReloadCommand(id="r1"))


@_command(app)
def url(ctx: typer.Context) -> None:
    """Print the current page URL."""
    _run(ctx, UrlCommand(id="r1"))


@_command(app)
def title(ctx: typer.Context) -> None:
    """Print the current page title."""
    _run(ctx, TitleCommand(id="r1"))


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@_command(app)
def snapshot(
    ctx: typer.Context,
    interactive: Annotated[
        bool,
        typer.Option("-i", "--interactive", help="List interactive elements only."),
    ] = False,
    selector: Annotated[
        str | None,
        typer.Option(
            "-s", "--selector", help="Scope to a CSS selector (default: body)."
        ),
    ] = None,
) -> None:
    """Print the page aria tree with @ref ids for interaction commands."""
    _run(
        ctx,
        SnapshotCommand(
            id="r1",
            params=SnapshotParams(interactive=interactive, selector=selector),
        ),
    )


# ---------------------------------------------------------------------------
# Interaction
# ---------------------------------------------------------------------------


@_command(app)
def click(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
) -> None:
    """Click the element at a snapshot @ref."""
    _run(ctx, ClickCommand(id="r1", params=RefParams(ref=ref)))


@_command(app)
def check(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
) -> None:
    """Toggle a checkbox or radio at a snapshot @ref."""
    _run(ctx, CheckCommand(id="r1", params=RefParams(ref=ref)))


@_command(app)
def hover(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
) -> None:
    """Hover over the element at a snapshot @ref."""
    _run(ctx, HoverCommand(id="r1", params=RefParams(ref=ref)))


@_command(app)
def fill(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
    text: Annotated[str, typer.Argument(help="Text to enter.")],
    humanize: Annotated[
        bool,
        typer.Option(
            " /--no-humanize",
            help=(
                "Human-typing is on by default. --no-humanize sets the value "
                "instantly: faster, but the instant input is trivially "
                "detectable as a bot."
            ),
        ),
    ] = True,
    wpm: Annotated[
        float, typer.Option("--wpm", help="Human typing speed in words per minute.")
    ] = 60.0,
) -> None:
    """Clear a field and type text into a snapshot @ref."""
    _run(
        ctx,
        FillCommand(
            id="r1",
            params=RefTextParams(ref=ref, text=text, humanize=humanize, wpm=wpm),
        ),
    )


@_command(app, name="type")
def type_(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
    text: Annotated[str, typer.Argument(help="Text to type.")],
    humanize: Annotated[
        bool,
        typer.Option(
            " /--no-humanize",
            help=(
                "Human-typing is on by default. --no-humanize sets the value "
                "instantly: faster, but the instant input is trivially "
                "detectable as a bot."
            ),
        ),
    ] = True,
    wpm: Annotated[
        float, typer.Option("--wpm", help="Human typing speed in words per minute.")
    ] = 60.0,
) -> None:
    """Type text into a snapshot @ref without clearing it first."""
    _run(
        ctx,
        TypeCommand(
            id="r1",
            params=RefTextParams(ref=ref, text=text, humanize=humanize, wpm=wpm),
        ),
    )


@_command(app)
def select(
    ctx: typer.Context,
    ref: Annotated[str, typer.Argument(help="Element @ref from snapshot.")],
    value: Annotated[str, typer.Argument(help="Option label to select.")],
) -> None:
    """Select a dropdown option by its visible label."""
    _run(ctx, SelectCommand(id="r1", params=SelectParams(ref=ref, value=value)))


@_command(app)
def press(
    ctx: typer.Context,
    key: Annotated[str, typer.Argument(help="Key or combo, e.g. Enter or Control+a.")],
) -> None:
    """Press a keyboard key or combination."""
    _run(ctx, PressCommand(id="r1", params=PressParams(key=key)))


# ---------------------------------------------------------------------------
# Data extraction
# ---------------------------------------------------------------------------


@_command(app)
def text(
    ctx: typer.Context,
    target: Annotated[str, typer.Argument(help="Snapshot @ref or CSS selector.")],
) -> None:
    """Print the text content of an element."""
    _run(ctx, TextCommand(id="r1", params=TextParams(target=target)))


@_command(app, name="eval")
def eval_(
    ctx: typer.Context,
    expression: Annotated[
        str, typer.Argument(help="JavaScript expression to evaluate.")
    ],
) -> None:
    """Evaluate a JavaScript expression in the page and print its result."""
    _run(ctx, EvalCommand(id="r1", params=EvalParams(expression=expression)))


@_command(app)
def screenshot(
    ctx: typer.Context,
    path: Annotated[
        str | None,
        typer.Argument(help="Output file; omit to return base64 JSON."),
    ] = None,
    full: Annotated[
        bool, typer.Option("--full", help="Capture the full scrollable page.")
    ] = False,
) -> None:
    """Capture a screenshot to a file or as base64 JSON."""
    _run(
        ctx,
        ScreenshotCommand(id="r1", params=ScreenshotParams(path=path, full_page=full)),
    )


@_command(app)
def pdf(
    ctx: typer.Context,
    path: Annotated[str, typer.Argument(help="Output PDF file path.")],
) -> None:
    """Save the current page as a PDF."""
    _run(ctx, PdfCommand(id="r1", params=PathParams(path=path)))


# ---------------------------------------------------------------------------
# Scroll & Wait
# ---------------------------------------------------------------------------


@_command(app)
def scroll(
    ctx: typer.Context,
    direction: Annotated[
        ScrollDirection, typer.Argument(help="Direction: up, down, left, or right.")
    ],
    amount: Annotated[
        int, typer.Argument(min=1, help="Distance in pixels (default 500).")
    ] = 500,
) -> None:
    """Scroll the page in a direction."""
    _run(
        ctx,
        ScrollCommand(id="r1", params=ScrollParams(direction=direction, amount=amount)),
    )


@_command(app)
def wait(
    ctx: typer.Context,
    target: Annotated[
        str | None,
        typer.Argument(help="Snapshot @ref, milliseconds, or CSS selector."),
    ] = None,
    url: Annotated[
        str | None,
        typer.Option("--url", help="Wait for a URL glob pattern, e.g. */dashboard."),
    ] = None,
) -> None:
    """Wait for a snapshot @ref, a delay, a selector, or a URL pattern."""
    if url is not None:
        params = WaitParams(url=url)
    elif target is None:
        raise typer.BadParameter(
            "provide @ref, milliseconds, a selector, or --url <pattern>"
        )
    elif target.startswith("@"):
        params = WaitParams(ref=target)
    elif target and target[0].isdigit():
        try:
            ms = int(target)
        except ValueError:
            raise typer.BadParameter(
                f"wait duration must be an integer, got '{target}'"
            ) from None
        if ms < 1:
            raise typer.BadParameter("wait duration must be >= 1")
        params = WaitParams(ms=ms)
    else:
        params = WaitParams(selector=target)
    _run(ctx, WaitCommand(id="r1", params=params))


# ---------------------------------------------------------------------------
# Tab management
# ---------------------------------------------------------------------------


@_command(app)
def tabs(ctx: typer.Context) -> None:
    """List open tabs."""
    _run(ctx, TabsCommand(id="r1"))


@_command(app)
def switch(
    ctx: typer.Context,
    index: Annotated[int, typer.Argument(help="Zero-based tab index from `tabs`.")],
) -> None:
    """Switch to the tab at a zero-based index."""
    _run(ctx, SwitchCommand(id="r1", params=SwitchParams(index=index)))


@_command(app, name="close-tab")
def close_tab(ctx: typer.Context) -> None:
    """Close the current tab."""
    _run(ctx, CloseTabCommand(id="r1"))


# ---------------------------------------------------------------------------
# Client-side commands (never reach the daemon via _run)
# ---------------------------------------------------------------------------


@_command(app)
def install(
    with_deps: Annotated[
        bool,
        typer.Option("--with-deps", help="Also install system libraries (Linux only)."),
    ] = False,
) -> None:
    """Download the Camoufox browser."""
    ops.install_browser(with_deps)


@_command(app)
def sessions(
    ctx: typer.Context,
    persistent: Annotated[
        bool,
        typer.Option("--persistent", help="List on-disk persistent profiles instead."),
    ] = False,
) -> None:
    """List active sessions, or persistent profiles with --persistent."""
    f = cast(Flags, ctx.obj)
    if persistent:
        _print_persistent_profiles(f.json_output)
        return

    try:
        active = ops.list_sessions(f.runtime_dir)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise typer.Exit(1) from e

    if f.json_output:
        print(json.dumps([s.model_dump() for s in active], indent=2))
    elif not active:
        print("No active sessions.")
    else:
        for s in active:
            print(f"{s.name} (browser: {s.browser})" if s.shared else s.name)


def _print_persistent_profiles(json_mode: bool) -> None:
    try:
        names = ops.list_persistent_sessions()
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise typer.Exit(1) from e

    if json_mode:
        print(json.dumps(names, indent=2))
    elif not names:
        print("No persistent profiles.")
    else:
        print(f"From {ops.PROFILES_DIR}/:\n")
        for s in names:
            print(f"  {s}")


@_command(app)
def close(ctx: typer.Context) -> None:
    """Close the current Session (and its Browser if no Sessions remain)."""
    f = cast(Flags, ctx.obj)
    sock = ops.get_socket_path(f.runtime_dir)
    cmd = CloseCommand(id="r1", session=f.session, share=f.share)
    try:
        response = ops.send_command(sock, cmd)
        print_response(response, f.json_output)
    except ops.ResponseError as e:
        _abort_on_response_error(e)
    except OSError:
        print_response(
            OkResponse(id="r1", data=ResponseData(closed=True)), f.json_output
        )


# ---------------------------------------------------------------------------
# Cookies sub-app
# ---------------------------------------------------------------------------

cookies_app = typer.Typer(help="Manage browser cookies.")
app.add_typer(cookies_app, name="cookies")


@_command(cookies_app, name="list")
def cookies_list(ctx: typer.Context) -> None:
    """Dump cookies as JSON."""
    _run(ctx, CookiesCommand(id="r1", params=CookiesParams(op="list")))


@_command(cookies_app)
def export(
    ctx: typer.Context,
    path: Annotated[str, typer.Argument(help="Destination JSON file (overwritten).")],
) -> None:
    """Export cookies to a JSON file."""
    _run(ctx, CookiesCommand(id="r1", params=CookiesParams(op="export", path=path)))


@_command(cookies_app, name="import")
def import_(
    ctx: typer.Context,
    path: Annotated[str, typer.Argument(help="Source JSON file with a cookie array.")],
) -> None:
    """Import cookies from a JSON file into the browser context."""
    _run(ctx, CookiesCommand(id="r1", params=CookiesParams(op="import", path=path)))


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------


def print_response(response: Response, json_mode: bool) -> None:
    if json_mode:
        print(response.model_dump_json(indent=2, exclude_none=True))
        return

    if isinstance(response, ErrorResponse):
        print(f"Error: {response.error}", file=sys.stderr)
        sys.exit(1)

    if response.data is None:
        return

    resp_data = response.data
    tabs = resp_data.tabs
    has_result = "result" in resp_data.model_fields_set
    if not has_result and resp_data.model_dump_json(exclude_none=True) == "{}":
        return

    has_snapshot = (
        resp_data.snapshot is not None
        or resp_data.snapshot_diff is not None
        or bool(resp_data.snapshot_unchanged)
    )

    if resp_data.url is not None:
        if resp_data.title is not None:
            print(resp_data.title)
        print(resp_data.url)

    if has_snapshot:
        _print_snapshot(resp_data)
    elif resp_data.text is not None:
        print(resp_data.text)
    elif has_result:
        v = resp_data.result
        print(
            "null"
            if v is None
            else json.dumps(v, ensure_ascii=False)
            if not isinstance(v, str)
            else v
        )
    elif resp_data.closed:
        pass  # silent
    elif resp_data.title is not None:
        print(resp_data.title)
    elif resp_data.url is None and tabs is None:
        print(resp_data.model_dump_json(indent=2, exclude_none=True))

    if tabs is not None:
        print(_format_tabs(tabs))


def _print_snapshot(resp_data: ResponseData) -> None:
    text = (
        resp_data.snapshot
        if resp_data.snapshot is not None
        else resp_data.snapshot_diff
    )
    if text is not None:
        print(text)
        if resp_data.snapshot_path is not None:
            print(f"[snapshot: {resp_data.snapshot_path}]")
    elif resp_data.snapshot_unchanged:
        if resp_data.snapshot_path is not None:
            print(f"(no change) [snapshot: {resp_data.snapshot_path}]")
        else:
            print("(no change)")


def _format_tabs(tabs: list[Tab]) -> str:
    if not tabs:
        return "(no tabs)"
    title_width = max(len(t.get("title") or "") for t in tabs)
    lines: list[str] = []
    for t in tabs:
        marker = "*" if t.get("active") else " "
        title = (t.get("title") or "").ljust(title_width)
        lines.append(f"{marker} {t['index']}  {title}  {t['url']}")
    return "\n".join(lines)


def main() -> None:
    app()
