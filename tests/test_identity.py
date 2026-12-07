from urllib.parse import quote, urlparse

import pytest

# Tests cover the internal proxy-URL rebuilder directly; it is module-private
# by design (an implementation helper, not public API).
from camoufox_cli.identity import (
    IDENTITY_FILENAME,
    IDENTITY_VERSION,
    Config,
    Geo,
    Identity,
    _proxy_url_with_auth,
    to_launch_kwargs,
)


class TestIdentityModels:
    def test_identity_constants_and_json_round_trip(self):
        assert IDENTITY_FILENAME == "camoufox-cli.json"
        assert IDENTITY_VERSION == 1

        geo = Geo(
            timezone="America/Toronto",
            latitude=43.65,
            longitude=-79.38,
            accuracy=100.0,
        )
        config = Config(
            canvas_aa_offset=12,
            canvas_aa_cap_offset=True,
            fonts_spacing_seed=42,
            timezone=geo.timezone,
            geolocation_latitude=geo.latitude,
            geolocation_longitude=geo.longitude,
            geolocation_accuracy=geo.accuracy,
        )
        identity = Identity(
            created_at="2026-01-01T00:00:00+00:00",
            os="linux",
            locale="en-CA, fr-CA",
            fingerprint={"screen": {"width": 1920}},
            config=config,
        )

        raw_json = identity.model_dump_json(by_alias=True, exclude_none=True)
        assert '"canvas:aaOffset":12' in raw_json
        assert '"canvas:aaCapOffset":true' in raw_json
        assert '"fonts:spacing_seed":42' in raw_json
        assert '"geolocation:latitude":43.65' in raw_json

        reloaded = Identity.model_validate_json(raw_json)
        assert reloaded == identity

        kwargs = to_launch_kwargs(reloaded)
        assert kwargs["os"] == "linux"
        assert kwargs["locale"] == ["en-CA", "fr-CA"]
        assert kwargs["config"] == {
            "canvas:aaOffset": 12,
            "canvas:aaCapOffset": True,
            "fonts:spacing_seed": 42,
            "timezone": "America/Toronto",
            "geolocation:latitude": 43.65,
            "geolocation:longitude": -79.38,
            "geolocation:accuracy": 100.0,
        }

    def test_config_preserves_unmodeled_camoufox_keys(self):
        cfg = Config.model_validate({"canvas:aaOffset": -5, "custom:flag": "yes"})
        assert cfg.canvas_aa_offset == -5
        dumped = cfg.model_dump(by_alias=True, exclude_none=True)
        assert dumped == {"canvas:aaOffset": -5, "custom:flag": "yes"}


class TestProxyUrlWithAuth:
    def test_no_auth_returns_server_unchanged(self):
        assert _proxy_url_with_auth("http://host:8080") == "http://host:8080"

    @pytest.mark.parametrize(
        ("username", "password"),
        [
            ("user", "p@ss"),
            ("user", "pa/ss"),
            ("u@s:er", "p:w@x/y"),
        ],
    )
    def test_special_chars_round_trip(self, username: str, password: str):
        proxy_url = (
            f"http://{quote(username, safe='')}:"
            + f"{quote(password, safe='')}@127.0.0.1:8080"
        )
        rebuilt = _proxy_url_with_auth(proxy_url)
        parsed = urlparse(rebuilt)
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port == 8080
        assert parsed.username == quote(username, safe="")
        assert parsed.password == quote(password, safe="")
