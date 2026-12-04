"""The platform's own owned kinds, registered with the ownership registry every epoch.

The registry is reset on each ``start()``; these in-house kinds re-register from a startup and
reload handler (a plugin's kind registers when its module is imported, as the scheduling
backend's schedule kind does).
"""

from __future__ import annotations

from tai42_contract.app import tai42_app


def register_platform_owned_kinds() -> None:
    """Register the platform's owned kinds, from the preset kind to the connection and the session kinds."""
    from tai42_skeleton.connectors.service.connection_service.ownership import connection_registration
    from tai42_skeleton.operations.conversations import route_registration
    from tai42_skeleton.operations.hooks import hook_registration
    from tai42_skeleton.operations.presets import preset_registration
    from tai42_skeleton.operations.sessions import agent_template_registration
    from tai42_skeleton.operations.trigger_links import trigger_link_registration
    from tai42_skeleton.sessions.ownership import session_registration
    from tai42_skeleton.storage.ownership import stored_file_registration

    for registration in (
        preset_registration(),
        agent_template_registration(),
        stored_file_registration(),
        hook_registration(),
        trigger_link_registration(),
        route_registration(),
        connection_registration(),
        session_registration(),
    ):
        tai42_app.ownership.register(registration)
