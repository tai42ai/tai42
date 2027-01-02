"""The platform's own owned kinds, registered with the ownership registry every epoch.

The registry is reset on each ``start()``; these in-house kinds re-register from a startup and
reload handler (a plugin's kind registers when its module is imported, as the scheduling
backend's schedule kind does).
"""

from __future__ import annotations

from tai42_contract.app import tai42_app


def register_platform_owned_kinds() -> None:
    """Register the platform's owned kinds."""
    from tai42_skeleton.connectors.custom.ownership import connector_registration
    from tai42_skeleton.connectors.service.connection_service.ownership import connection_registration
    from tai42_skeleton.jq_library.ownership import jq_library_file_registration
    from tai42_skeleton.operations.conversations import route_registration
    from tai42_skeleton.operations.hooks import hook_registration
    from tai42_skeleton.operations.presets.ownership import preset_registration
    from tai42_skeleton.operations.sessions import agent_template_registration
    from tai42_skeleton.operations.trigger_links import trigger_link_registration
    from tai42_skeleton.publications.ownership import publication_registration
    from tai42_skeleton.sandbox_profiles.ownership import sandbox_profile_registration
    from tai42_skeleton.sessions.ownership import session_registration
    from tai42_skeleton.states.ownership import state_registration, state_template_registration
    from tai42_skeleton.storage.kind_registration import stored_file_registration
    from tai42_skeleton.variables.ownership import variable_registration

    for registration in (
        preset_registration(),
        agent_template_registration(),
        stored_file_registration(),
        hook_registration(),
        trigger_link_registration(),
        route_registration(),
        connector_registration(),
        connection_registration(),
        session_registration(),
        sandbox_profile_registration(),
        publication_registration(),
        variable_registration(),
        state_registration(),
        state_template_registration(),
        jq_library_file_registration(),
    ):
        tai42_app.ownership.register(registration)
