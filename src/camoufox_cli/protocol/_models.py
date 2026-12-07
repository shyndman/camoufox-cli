"""Wire-protocol Pydantic models for CLI <-> daemon JSON-line frames.

Each command is ``{id, action, params}`` (plus ``session`` and optional
``share`` on Session-scoped commands). Per-action param models forbid extra
keys so CLI/daemon drift surfaces immediately at decode time.

In-process-only shapes (``Tab``, ``Flags``, ``ProxySettings``) live in
``types.py``; persistent identity models live in ``identity.py``.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, ClassVar, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from ..launch_config import BrowserLaunchConfig
from ..types import DEFAULT_IDLE_TIMEOUT, DEFAULT_SESSION, Tab

NonEmptyStr = Annotated[str, Field(min_length=1)]

# ===========================================================================
# Commands
# ===========================================================================


class _Params(BaseModel):
    """Base for command params: reject unknown keys to catch drift."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")


class _NoParams(_Params):
    """Commands that take no parameters."""


class _Command(BaseModel):
    """Base wire command envelope."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    id: str


class SessionCommandBase(_Command):
    """Base wire envelope for Session-scoped commands."""

    session: str = DEFAULT_SESSION
    share: str | None = None


# --- Navigation ------------------------------------------------------------


class OpenParams(_Params):
    url: NonEmptyStr
    headless: bool | None = None
    timeout: float = Field(default=DEFAULT_IDLE_TIMEOUT, ge=0)
    persistent: str | None = None
    proxy: str | None = None
    geoip: bool | None = None
    locale: str | None = None
    clone_from: str | None = None

    def launch_config(self) -> BrowserLaunchConfig:
        """Convert wire launch fields into a ``BrowserLaunchConfig``."""
        return BrowserLaunchConfig.from_optional(
            headless=self.headless,
            persistent=self.persistent,
            proxy=self.proxy,
            geoip=self.geoip,
            locale=self.locale,
            clone_from=self.clone_from,
        )


class OpenCommand(SessionCommandBase):
    action: Literal["open"] = "open"
    params: OpenParams


class BackCommand(SessionCommandBase):
    action: Literal["back"] = "back"
    params: _NoParams = _NoParams()


class ForwardCommand(SessionCommandBase):
    action: Literal["forward"] = "forward"
    params: _NoParams = _NoParams()


class ReloadCommand(SessionCommandBase):
    action: Literal["reload"] = "reload"
    params: _NoParams = _NoParams()


class UrlCommand(SessionCommandBase):
    action: Literal["url"] = "url"
    params: _NoParams = _NoParams()


class TitleCommand(SessionCommandBase):
    action: Literal["title"] = "title"
    params: _NoParams = _NoParams()


class CloseCommand(SessionCommandBase):
    action: Literal["close"] = "close"
    params: _NoParams = _NoParams()


# --- Snapshot --------------------------------------------------------------


class SnapshotParams(_Params):
    interactive: bool = False
    selector: str | None = None


class SnapshotCommand(SessionCommandBase):
    action: Literal["snapshot"] = "snapshot"
    params: SnapshotParams = SnapshotParams()


# --- Interaction -----------------------------------------------------------


class RefParams(_Params):
    ref: NonEmptyStr


class ClickCommand(SessionCommandBase):
    action: Literal["click"] = "click"
    params: RefParams


class CheckCommand(SessionCommandBase):
    action: Literal["check"] = "check"
    params: RefParams


class HoverCommand(SessionCommandBase):
    action: Literal["hover"] = "hover"
    params: RefParams


class RefTextParams(_Params):
    ref: NonEmptyStr
    text: str
    humanize: bool = True
    wpm: float = 60.0


class FillCommand(SessionCommandBase):
    action: Literal["fill"] = "fill"
    params: RefTextParams


class TypeCommand(SessionCommandBase):
    action: Literal["type"] = "type"
    params: RefTextParams


class SelectParams(_Params):
    ref: NonEmptyStr
    value: str


class SelectCommand(SessionCommandBase):
    action: Literal["select"] = "select"
    params: SelectParams


class PressParams(_Params):
    key: NonEmptyStr


class PressCommand(SessionCommandBase):
    action: Literal["press"] = "press"
    params: PressParams


# --- Data extraction -------------------------------------------------------


class TextParams(_Params):
    target: NonEmptyStr


class TextCommand(SessionCommandBase):
    action: Literal["text"] = "text"
    params: TextParams


class EvalParams(_Params):
    expression: NonEmptyStr


class EvalCommand(SessionCommandBase):
    action: Literal["eval"] = "eval"
    params: EvalParams


class ScreenshotParams(_Params):
    path: str | None = None
    full_page: bool = False


class ScreenshotCommand(SessionCommandBase):
    action: Literal["screenshot"] = "screenshot"
    params: ScreenshotParams = ScreenshotParams()


class PathParams(_Params):
    path: NonEmptyStr


class PdfCommand(SessionCommandBase):
    action: Literal["pdf"] = "pdf"
    params: PathParams


# --- Scroll & wait ---------------------------------------------------------


class ScrollDirection(StrEnum):
    up = "up"
    down = "down"
    left = "left"
    right = "right"


class ScrollParams(_Params):
    direction: ScrollDirection = ScrollDirection.down
    amount: int = 500


class ScrollCommand(SessionCommandBase):
    action: Literal["scroll"] = "scroll"
    params: ScrollParams


class WaitParams(_Params):
    ms: int | None = Field(default=None, ge=1)
    ref: NonEmptyStr | None = None
    selector: NonEmptyStr | None = None
    url: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _require_exactly_one_target(self) -> WaitParams:
        count = sum(
            value is not None for value in (self.ms, self.ref, self.selector, self.url)
        )
        if count != 1:
            raise ValueError("wait requires exactly one of ms, ref, selector, or url")
        return self


class WaitCommand(SessionCommandBase):
    action: Literal["wait"] = "wait"
    params: WaitParams


# --- Tab management --------------------------------------------------------


class TabsCommand(SessionCommandBase):
    action: Literal["tabs"] = "tabs"
    params: _NoParams = _NoParams()


class SwitchParams(_Params):
    index: int


class SwitchCommand(SessionCommandBase):
    action: Literal["switch"] = "switch"
    params: SwitchParams


class CloseTabCommand(SessionCommandBase):
    action: Literal["close-tab"] = "close-tab"
    params: _NoParams = _NoParams()


# --- Daemon-level commands -------------------------------------------------


class SessionsCommand(_Command):
    action: Literal["sessions"] = "sessions"
    params: _NoParams = _NoParams()


# --- Cookies ---------------------------------------------------------------


class CookiesParams(_Params):
    op: Literal["list", "export", "import"] = "list"
    path: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _validate_path_for_op(self) -> CookiesParams:
        if self.op == "list" and self.path is not None:
            raise ValueError("'path' is not allowed for cookies list")
        if self.op in ("export", "import") and self.path is None:
            raise ValueError(f"Missing 'path' parameter for {self.op}")
        return self


class CookiesCommand(SessionCommandBase):
    action: Literal["cookies"] = "cookies"
    params: CookiesParams = CookiesParams()


# --- Discriminated unions --------------------------------------------------

SessionCommand = Annotated[
    OpenCommand
    | BackCommand
    | ForwardCommand
    | ReloadCommand
    | UrlCommand
    | TitleCommand
    | CloseCommand
    | SnapshotCommand
    | ClickCommand
    | FillCommand
    | TypeCommand
    | SelectCommand
    | CheckCommand
    | HoverCommand
    | PressCommand
    | TextCommand
    | EvalCommand
    | ScreenshotCommand
    | PdfCommand
    | ScrollCommand
    | WaitCommand
    | TabsCommand
    | SwitchCommand
    | CloseTabCommand
    | CookiesCommand,
    Field(discriminator="action"),
]

Command = Annotated[
    SessionCommand | SessionsCommand,
    Field(discriminator="action"),
]


# ===========================================================================
# Responses
# ===========================================================================


class SessionInfo(BaseModel):
    """Wire representation of one active Session returned by ``sessions``."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    name: str
    browser: str
    shared: bool


class ResponseData(BaseModel):
    """The ``data`` payload of an ok response.

    Every key is optional — each command fills only the subset it produces.
    Unknown keys are forbidden so CLI/daemon response drift surfaces immediately.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    url: str | None = None
    title: str | None = None
    snapshot: str | None = None
    snapshot_diff: str | None = None
    snapshot_unchanged: bool | None = None
    snapshot_path: str | None = None
    text: str | None = None
    result: JsonValue = None
    path: str | None = None
    base64: str | None = None
    closed: bool | None = None
    count: int | None = None
    tabs: list[Tab] | None = None
    sessions: list[SessionInfo] | None = None
    cookies: list[dict[str, JsonValue]] | None = None

    @model_serializer(mode="wrap")
    def _preserve_explicit_null_result(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        """Keep ``"result": null`` when ``eval`` explicitly returned ``None``."""
        serialized = cast("dict[str, object]", handler(self))
        if "result" in self.model_fields_set and self.result is None:
            serialized["result"] = None
        return serialized


class OkResponse(BaseModel):
    id: str
    success: Literal[True] = True
    data: ResponseData | None = None


class ErrorResponse(BaseModel):
    id: str
    success: Literal[False] = False
    error: str


Response = Annotated[
    OkResponse | ErrorResponse,
    Field(discriminator="success"),
]

_ = ResponseData.model_rebuild()
