"""The deployment's own origin, its OAuth callback address, and the origin allow-list."""

from __future__ import annotations

from typing import cast

import pytest
from starlette.requests import Request
from tai42_kit.settings import reset_all_settings

import tai42_skeleton.connectors.oauth.redirect as redirect_mod
from tai42_skeleton.connectors.oauth.client import RedirectUriNotAllowedError
from tai42_skeleton.connectors.oauth.redirect import (
    callback_uri,
    callback_uris,
    compute_deployment_origin,
    validate_origin_allowed,
)


class _FakeRequest:
    def __init__(self, *, origin: str | None, base_url: str) -> None:
        self.headers = {"origin": origin} if origin is not None else {}
        self.base_url = base_url


class _FakeEngineConfig:
    def __init__(self, redirect_uri_allowlist_origins: list[str] | None = None) -> None:
        self.redirect_uri_allowlist_origins = (
            redirect_uri_allowlist_origins
            if redirect_uri_allowlist_origins is not None
            else ["https://app.example.com"]
        )


@pytest.fixture
def engine_cfg(monkeypatch):
    """Isolate the redirect helpers from the process-global settings cache."""
    cfg = _FakeEngineConfig()
    monkeypatch.setattr(redirect_mod, "connector_engine_config", lambda: cfg)
    return cfg


# compute_deployment_origin reads request.headers.get("origin") and request.base_url. starlette
# Request is a concrete class (not a Protocol), so the structural stand-in is cast to it.
def test_origin_header_preferred(engine_cfg):
    req = _FakeRequest(origin="https://app.example.com", base_url="https://api.x/")
    assert compute_deployment_origin(cast(Request, req)) == "https://app.example.com"


def test_origin_trailing_slash_stripped(engine_cfg):
    req = _FakeRequest(origin="https://app.example.com/", base_url="https://api.x/")
    assert compute_deployment_origin(cast(Request, req)) == "https://app.example.com"


def test_falls_back_to_base_url_when_no_origin(engine_cfg):
    req = _FakeRequest(origin=None, base_url="https://api.example.com/")
    assert compute_deployment_origin(cast(Request, req)) == "https://api.example.com"


def test_falls_back_when_origin_not_http_scheme(engine_cfg):
    """A non-http(s) Origin (e.g. a file:// or null origin) is ignored."""
    req = _FakeRequest(origin="null", base_url="https://api.example.com/")
    assert compute_deployment_origin(cast(Request, req)) == "https://api.example.com"


def test_falls_back_when_origin_blank(engine_cfg):
    req = _FakeRequest(origin="   ", base_url="https://api.example.com/")
    assert compute_deployment_origin(cast(Request, req)) == "https://api.example.com"


# -- Origin allow-list validation (fail-closed) ------------------------------


def test_validate_origin_allowed_passes_for_listed_origin(engine_cfg):
    engine_cfg.redirect_uri_allowlist_origins = ["https://app.example.com", "http://localhost:5173"]
    assert validate_origin_allowed("https://app.example.com") == "https://app.example.com"


def test_validate_origin_allowed_rejects_spoofed_origin(engine_cfg):
    """A spoofed Origin header must not be signed into state — an
    off-list origin is rejected fail-closed before the flow can start."""
    engine_cfg.redirect_uri_allowlist_origins = ["https://app.example.com"]
    with pytest.raises(RedirectUriNotAllowedError, match="not in the redirect_uri allow-list"):
        validate_origin_allowed("https://evil.com")


def test_validate_origin_allowed_rejects_when_allowlist_empty(engine_cfg):
    engine_cfg.redirect_uri_allowlist_origins = []
    with pytest.raises(RedirectUriNotAllowedError):
        validate_origin_allowed("https://app.example.com")


def test_callback_uri_appends_the_default_callback_page():
    assert callback_uri("https://app.example.com") == "https://app.example.com/oauth-bridge.html"


def test_callback_uri_appends_the_declared_callback_path(monkeypatch):
    monkeypatch.setenv("HOSTED_UI_OAUTH_CALLBACK_PATH", "/cb.html")
    assert callback_uri("https://app.example.com") == "https://app.example.com/cb.html"


def test_callback_uris_are_the_callback_on_each_listed_origin(monkeypatch):
    monkeypatch.setenv("CONNECTORS_REDIRECT_URI_ALLOWLIST", "https://a.example.com, http://localhost:5173/")
    reset_all_settings()
    assert callback_uris() == [callback_uri("https://a.example.com"), callback_uri("http://localhost:5173")]
