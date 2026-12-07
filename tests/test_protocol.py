"""Tests for the unified JSON-line wire protocol codec and models."""

import json
import logging

import pytest
from pydantic import ValidationError

from camoufox_cli.protocol import (
    CloseCommand,
    CookiesCommand,
    ErrorResponse,
    FillCommand,
    OkResponse,
    OpenCommand,
    OpenParams,
    RefTextParams,
    ResponseData,
    SessionsCommand,
    TypeCommand,
    WaitCommand,
    decode_command,
    decode_response,
    encode_command,
    encode_response,
    error_response,
    ok_response,
)


class TestDecodeCommand:
    def test_valid_open_command(self):
        result = decode_command(
            '{"id": "r1", "action": "open", "params": {"url": "https://example.com"}}'
        )
        assert isinstance(result, OpenCommand)
        assert result.id == "r1"
        assert result.params.url == "https://example.com"

    def test_strips_surrounding_whitespace(self):
        result = decode_command('  {"id": "r2", "action": "close"}  \n')
        assert isinstance(result, CloseCommand)
        assert result.id == "r2"

    def test_preserves_unicode(self):
        result = decode_command(
            '{"id": "r3", "action": "fill", "params": {"ref": "@e1", "text": "你好"}}'
        )
        assert isinstance(result, FillCommand)
        assert result.params.text == "你好"

    def test_valid_sessions_command(self):
        result = decode_command('{"id": "s1", "action": "sessions"}')
        assert isinstance(result, SessionsCommand)
        assert result.id == "s1"

    def test_invalid_json_returns_error_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ):
        with caplog.at_level(logging.WARNING, logger="camoufox_cli.protocol"):
            result = decode_command("not json")

        assert isinstance(result, ErrorResponse)
        assert result.id == "?"
        assert result.error.startswith("Invalid JSON:")
        assert "malformed JSON" in caplog.text

    def test_non_object_json_returns_error(self):
        result = decode_command("[1, 2, 3]")
        assert isinstance(result, ErrorResponse)
        assert result.id == "?"
        assert result.error.startswith("Invalid JSON:")

    def test_unknown_action_preserves_id_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ):
        with caplog.at_level(logging.WARNING, logger="camoufox_cli.protocol"):
            result = decode_command('{"id": "req-9", "action": "nonexistent"}')

        assert isinstance(result, ErrorResponse)
        assert result.id == "req-9"
        assert result.error == "Unknown action: nonexistent"
        assert "nonexistent" in caplog.text

    def test_missing_action_reports_unknown_none(self):
        result = decode_command('{"id": "r1", "params": {}}')
        assert isinstance(result, ErrorResponse)
        assert result.id == "r1"
        assert result.error == "Unknown action: None"

    def test_missing_id_defaults_to_question_mark(self):
        result = decode_command('{"action": "nonexistent"}')
        assert isinstance(result, ErrorResponse)
        assert result.id == "?"
        assert result.error == "Unknown action: nonexistent"

    def test_install_action_rejected_as_unknown(self):
        result = decode_command('{"id": "r1", "action": "install", "params": {}}')
        assert isinstance(result, ErrorResponse)
        assert result.id == "r1"
        assert result.error == "Unknown action: install"

    def test_validation_error_formatted_with_loc_and_logged(
        self, caplog: pytest.LogCaptureFixture
    ):
        with caplog.at_level(logging.WARNING, logger="camoufox_cli.protocol"):
            result = decode_command(
                '{"id": "r4", "action": "close", "params": {"all": true}}'
            )

        assert isinstance(result, ErrorResponse)
        assert result.id == "r4"
        assert result.error.startswith("Invalid command (")
        assert "all" in result.error
        assert "r4" in caplog.text

    def test_missing_required_param_returns_error(self):
        result = decode_command('{"id": "r5", "action": "open", "params": {}}')
        assert isinstance(result, ErrorResponse)
        assert result.id == "r5"
        assert result.error.startswith("Invalid command (")
        assert "url" in result.error


class TestEncodeCommand:
    def test_round_trip_and_excludes_none(self):
        cmd = OpenCommand(id="r1", params=OpenParams(url="https://example.com"))
        wire = encode_command(cmd)
        assert wire.endswith(b"\n")
        assert b"null" not in wire
        assert decode_command(wire.decode("utf-8")) == cmd

    def test_unicode_preserved(self):
        cmd = FillCommand(id="r1", params=RefTextParams(ref="@e1", text="你好"))
        wire = encode_command(cmd)
        assert "你好" in wire.decode("utf-8")
        assert b"\\u" not in wire


class TestEncodeDecodeResponse:
    def test_encode_basic(self):
        result = encode_response(OkResponse(id="r1"))
        assert result == b'{"id":"r1","success":true}\n'

    def test_encode_unicode(self):
        result = encode_response(ok_response("r1", {"title": "腾讯网"}))
        assert "腾讯网" in result.decode("utf-8")
        assert b"\\u" not in result  # non-ascii preserved

    def test_encode_ends_with_newline(self):
        result = encode_response(OkResponse(id="r1"))
        assert result.endswith(b"\n")

    def test_decode_ok_and_error_round_trip(self):
        ok = ok_response("r1", {"url": "https://example.com"})
        assert decode_response(encode_response(ok)) == ok
        assert decode_response(encode_response(ok).decode("utf-8")) == ok

        err = error_response("r2", "boom")
        assert decode_response(encode_response(err)) == err

    def test_preserves_explicit_null_result_while_omitting_other_none_fields(self):
        resp = OkResponse(id="r1", data=ResponseData(result=None))
        wire = encode_response(resp)
        assert wire == b'{"id":"r1","success":true,"data":{"result":null}}\n'

        decoded = decode_response(wire)
        assert isinstance(decoded, OkResponse)
        assert decoded.data is not None
        assert "result" in decoded.data.model_fields_set
        assert decoded.data.result is None

        url_wire = encode_response(ok_response("r2", {"url": "https://example.com"}))
        assert b"null" not in url_wire
        assert b"result" not in url_wire

    def test_decode_invalid_response_raises_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ):
        with (
            caplog.at_level(logging.WARNING, logger="camoufox_cli.protocol"),
            pytest.raises(ValidationError),
        ):
            _ = decode_response(b'{"not": "a response"}\n')

        assert "Failed to decode wire response" in caplog.text


class TestOkResponse:
    def test_without_data(self):
        resp = ok_response("r1")
        assert isinstance(resp, OkResponse)
        assert resp.id == "r1"
        assert resp.success is True
        assert resp.data is None

    def test_with_data(self):
        resp = ok_response("r1", {"url": "https://example.com"})
        assert resp.data is not None
        assert resp.data.url == "https://example.com"

    def test_with_none_data(self):
        resp = ok_response("r1", None)
        assert resp.data is None


class TestErrorResponse:
    def test_basic(self):
        resp = error_response("r1", "something went wrong")
        assert isinstance(resp, ErrorResponse)
        assert resp.id == "r1"
        assert resp.success is False
        assert resp.error == "something went wrong"

    def test_preserves_id(self):
        resp = error_response("abc123", "err")
        assert resp.id == "abc123"


class TestParameterValidation:
    @pytest.mark.parametrize(
        ("action", "params", "field_name"),
        [
            ("open", {"url": ""}, "url"),
            ("click", {"ref": ""}, "ref"),
            ("check", {"ref": ""}, "ref"),
            ("hover", {"ref": ""}, "ref"),
            ("fill", {"ref": "", "text": "hi"}, "ref"),
            ("type", {"ref": "", "text": "hi"}, "ref"),
            ("select", {"ref": "", "value": "opt"}, "ref"),
            ("press", {"key": ""}, "key"),
            ("text", {"target": ""}, "target"),
            ("eval", {"expression": ""}, "expression"),
            ("pdf", {"path": ""}, "path"),
        ],
    )
    def test_rejects_empty_required_strings(
        self, action: str, params: dict[str, object], field_name: str
    ):
        line = json.dumps({"id": "r1", "action": action, "params": params})
        result = decode_command(line)
        assert isinstance(result, ErrorResponse)
        assert result.id == "r1"
        assert result.error.startswith("Invalid command (")
        assert field_name in result.error

    @pytest.mark.parametrize("action", ["fill", "type"])
    def test_fill_and_type_allow_empty_text(self, action: str):
        line = json.dumps(
            {"id": "r1", "action": action, "params": {"ref": "@e1", "text": ""}}
        )
        result = decode_command(line)
        assert isinstance(result, (FillCommand, TypeCommand))
        assert result.params.text == ""

    @pytest.mark.parametrize(
        "params",
        [
            {"ms": 1},
            {"ref": "@e1"},
            {"selector": ".ready"},
            {"url": "*/dashboard"},
        ],
    )
    def test_wait_accepts_single_valid_target(self, params: dict[str, object]):
        line = json.dumps({"id": "r1", "action": "wait", "params": params})
        result = decode_command(line)
        assert isinstance(result, WaitCommand)

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"ms": 0},
            {"ms": -10},
            {"ref": ""},
            {"selector": ""},
            {"url": ""},
            {"ms": 100, "ref": "@e1"},
            {"ref": "@e1", "selector": ".x"},
            {"selector": ".x", "url": "*/a"},
        ],
    )
    def test_wait_rejects_invalid_or_ambiguous_targets(self, params: dict[str, object]):
        line = json.dumps({"id": "r1", "action": "wait", "params": params})
        result = decode_command(line)
        assert isinstance(result, ErrorResponse)
        assert result.id == "r1"
        assert result.error.startswith("Invalid command (")

    @pytest.mark.parametrize(
        "params",
        [
            {},
            {"op": "list"},
            {"op": "export", "path": "/tmp/cookies.json"},
            {"op": "import", "path": "/tmp/cookies.json"},
        ],
    )
    def test_cookies_accepts_valid_op_and_path(self, params: dict[str, object]):
        line = json.dumps({"id": "r1", "action": "cookies", "params": params})
        result = decode_command(line)
        assert isinstance(result, CookiesCommand)

    @pytest.mark.parametrize(
        "params",
        [
            {"op": "list", "path": "/tmp/cookies.json"},
            {"op": "export"},
            {"op": "export", "path": ""},
            {"op": "import"},
            {"op": "import", "path": ""},
        ],
    )
    def test_cookies_rejects_invalid_op_and_path(self, params: dict[str, object]):
        line = json.dumps({"id": "r1", "action": "cookies", "params": params})
        result = decode_command(line)
        assert isinstance(result, ErrorResponse)
        assert result.id == "r1"
        assert result.error.startswith("Invalid command (")


class TestResponseDataStrict:
    def test_rejects_unknown_extra_fields(self):
        with pytest.raises(ValidationError):
            _ = ResponseData.model_validate({"unexpected": 123})

    def test_ok_response_rejects_unknown_extra_fields(self):
        with pytest.raises(ValidationError):
            _ = ok_response("r1", {"unexpected": 123})

    def test_decode_response_rejects_unknown_extra_fields(self):
        with pytest.raises(ValidationError):
            _ = decode_response(b'{"id":"r1","success":true,"data":{"unexpected":1}}\n')
