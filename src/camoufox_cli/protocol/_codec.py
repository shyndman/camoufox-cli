"""JSON-line framing and validated wire-protocol codec.

Provides single-step command decoding from a JSON line to a typed ``Command``
(or graceful ``ErrorResponse``), Session-scoped command decoding, and
command/response encoding and decoding shared by both CLI and daemon.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from pydantic import JsonValue, TypeAdapter, ValidationError

from ._models import (
    Command,
    ErrorResponse,
    OkResponse,
    Response,
    ResponseData,
    SessionCommand,
)

logger = logging.getLogger(__name__)

_UNKNOWN_ACTION_ERRORS = frozenset({"union_tag_not_found", "union_tag_invalid"})

_command_line_adapter: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(
    dict[str, JsonValue]
)
_command_adapter: TypeAdapter[Command] = TypeAdapter(Command)
_session_command_adapter: TypeAdapter[SessionCommand] = TypeAdapter(SessionCommand)
_response_adapter: TypeAdapter[Response] = TypeAdapter(Response)


def _format_validation_error(exc: ValidationError) -> str:
    err = exc.errors()[0]
    loc = ".".join(str(p) for p in err["loc"]) or "command"
    msg = err["msg"].removeprefix("Value error, ")
    return f"Invalid command ({loc}): {msg}"


def _decode_mapping[T](
    raw: Mapping[str, object], adapter: TypeAdapter[T]
) -> T | ErrorResponse:
    cmd_id = str(raw.get("id", "?"))

    try:
        return adapter.validate_python(raw)
    except ValidationError as exc:
        err = exc.errors()[0]
        if err["type"] in _UNKNOWN_ACTION_ERRORS:
            action = raw.get("action")
            logger.warning("Rejected unknown action=%r (id=%s)", action, cmd_id)
            return error_response(cmd_id, f"Unknown action: {action}")

        message = _format_validation_error(exc)
        logger.warning("Rejected invalid command (id=%s): %s", cmd_id, message)
        return error_response(cmd_id, message)


def decode_command(line: str) -> Command | ErrorResponse:
    """Decode and validate a JSON-line wire frame into a ``Command`` or error."""
    try:
        raw = _command_line_adapter.validate_json(line.strip())
    except ValidationError as exc:
        logger.warning("Rejected malformed JSON command frame: %s", exc)
        return error_response("?", f"Invalid JSON: {exc}")

    return _decode_mapping(raw, _command_adapter)


def decode_session_command(raw: Mapping[str, object]) -> SessionCommand | ErrorResponse:
    """Validate a raw command dict into a Session-scoped ``SessionCommand``."""
    return _decode_mapping(raw, _session_command_adapter)


def encode_command(command: Command) -> bytes:
    """Encode a typed ``Command`` to a newline-delimited UTF-8 JSON frame."""
    return _command_adapter.dump_json(command, exclude_none=True) + b"\n"


def decode_response(raw: bytes | str) -> Response:
    """Decode a JSON-line response frame into a typed ``Response``."""
    try:
        return _response_adapter.validate_json(raw)
    except ValidationError as exc:
        logger.warning("Failed to decode wire response frame: %s", exc)
        raise


def encode_response(response: Response) -> bytes:
    """Encode a typed ``Response`` to a newline-delimited UTF-8 JSON frame."""
    return _response_adapter.dump_json(response, exclude_none=True) + b"\n"


def ok_response(
    id: str, data: ResponseData | dict[str, object] | None = None
) -> OkResponse:
    """Construct an ``OkResponse``, validating dict payloads into ``ResponseData``."""
    if data is None:
        return OkResponse(id=id)
    if isinstance(data, ResponseData):
        return OkResponse(id=id, data=data)
    return OkResponse(id=id, data=ResponseData.model_validate(data))


def error_response(id: str, error: str) -> ErrorResponse:
    """Construct an ``ErrorResponse`` preserving the request ``id``."""
    return ErrorResponse(id=id, error=error)
