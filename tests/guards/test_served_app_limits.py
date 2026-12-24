"""Every app served over HTTP caps request bodies and audits requests, and every surface limits public routes."""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.instances import shipped_classes
from _whole_repo_checks.served_apps import served_apps
from _whole_repo_checks.source_calls import SourceCall, names_used, product_calls, product_modules, source_calls

ROOT = Path(__file__).resolve().parents[2]

_MIDDLEWARE = {"BodyLimitMiddleware", "AuditLogMiddleware"}


def _middleware_used(call: SourceCall) -> set[str]:
    """Every name in the middleware the call hands over, followed through the functions of its module."""
    return names_used(call.module, [item.value for item in call.node.keywords if item.arg == "middleware"])


def _limits_public_routes(call: SourceCall) -> bool:
    """Whether the function that makes the surface registers the rate limiter on it."""
    return any(
        inner.scope is call.scope
        and inner.name == "middleware"
        and "RateLimitMiddleware" in {call.module.dotted(argument).rpartition(".")[2] for argument in inner.node.args}
        for inner in source_calls([call.module])
    )


def test_every_served_app_carries_the_limits() -> None:
    apps = served_apps(ROOT)
    surface_classes = shipped_classes(product_modules(ROOT), "HttpSurface")
    surfaces = [call for call in product_calls(ROOT) if surface_classes.made_by(call)]
    assert apps
    assert surfaces
    unguarded = [
        DoorBehaviour.SERVED_APP_LIMITS.unguarded(
            app.call.door, app.call.place, f"{app.served_by} serves an app without {' and '.join(missing)}"
        )
        for app in apps
        if (missing := sorted(_MIDDLEWARE - _middleware_used(app.call)))
    ]
    unguarded += [
        DoorBehaviour.SERVED_APP_LIMITS.unguarded(
            surface.door, surface.place, "an HttpSurface without RateLimitMiddleware"
        )
        for surface in surfaces
        if not _limits_public_routes(surface)
    ]
    report = door_report(ROOT, DoorBehaviour.SERVED_APP_LIMITS, unguarded)
    assert not report, report
