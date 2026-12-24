"""Every route a plugin serves without a platform credential authenticates its caller itself."""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.live_doors import PublicPluginRoute, public_plugin_routes

ROOT = Path(__file__).resolve().parents[2]

# Per package, the guards a public route reaches, by the route or by the method of every other route of the package.
_GUARDS: dict[str, dict[str, set[str]]] = {
    "tai42_accounts_postgres": {
        "POST /api/login/password": {"tai42_accounts_postgres.hashing.verify_password"},
        # Accepting an invite spends its one-time token.
        "POST /api/login/invite/accept": {"tai42_accounts_postgres.stores.InvitesStore.consume"},
    },
    "tai42_channel_slack": {"POST": {"tai42_channel_slack.inbound.verification.read_verified_body"}},
    "tai42_channel_telegram": {"POST": {"tai42_channel_telegram.inbound._verify_secret"}},
    "tai42_channel_twilio": {"POST": {"tai42_channel_twilio.inbound._authenticated_form_pairs"}},
    "tai42_channel_web": {
        # A POST acts for the visitor, so no page of another site may send it. A GET opens the chat page, which any site
        # may link to, or reads the stream.
        "GET": {"tai42_channel_web.session.session_token"},
        "POST": {"tai42_channel_web.session.session_token", "tai42_channel_web.session.is_cross_origin"},
    },
    "tai42_channel_whatsapp": {
        "GET": {"tai42_channel_whatsapp.inbound.auth.verify_handshake"},
        "POST": {"tai42_channel_whatsapp.inbound.auth.validate_signature"},
    },
}


def _missing(route: PublicPluginRoute) -> str | None:
    """What ``route`` lacks, ``None`` when it reaches every guard named for it."""
    named = _GUARDS.get(route.package, {})
    guards = named.get(f"{route.method} {route.path}", named.get(route.method))
    if guards is None:
        return f"{route.package} names no guard for {route.method} {route.path}"
    lacking = sorted(guards - route.reaches)
    return f"its handler never reaches {', nor '.join(lacking)}" if lacking else None


def test_every_public_plugin_route_reaches_its_guard() -> None:
    unguarded = [
        DoorBehaviour.PUBLIC_ROUTE_AUTH.unguarded(f"{route.method} {route.path}", route.place, missing)
        for route in public_plugin_routes(ROOT)
        if (missing := _missing(route)) is not None
    ]
    report = door_report(ROOT, DoorBehaviour.PUBLIC_ROUTE_AUTH, unguarded)
    assert not report, report
