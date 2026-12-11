"""Runtime state on a settings object is never an env setting an operator could set."""

from __future__ import annotations

from tai42_skeleton.access_control.settings import AccessControlSettings


def test_compiled_path_patterns_follow_the_configured_rules() -> None:
    settings = AccessControlSettings(
        path_patterns={r"/api/x/[^/]+": "/api/x/{id}"},
        always_public_route_patterns=(r"/api/pub/.*",),
    )
    [(pattern, template)] = settings.compiled_patterns
    assert pattern.fullmatch("/api/x/1")
    assert template == "/api/x/{id}"
    [public] = settings.compiled_always_public_route_patterns
    assert public.fullmatch("/api/pub/a")


def test_admin_services_are_injected_at_runtime() -> None:
    settings = AccessControlSettings()
    assert settings.admin is None
    services = object()
    settings.admin = services
    assert settings.admin is services
    assert "admin" not in settings.model_dump()
