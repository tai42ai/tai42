"""The platform's own kinds of place, registered with the media formats' registry at startup and reload."""

from __future__ import annotations

from tai42_skeleton.media_formats.places import register_conversion_place_kind


def register_platform_conversion_place_kinds() -> None:
    """Register each platform record kind that holds conversion lines, as its own module describes it."""
    from tai42_skeleton.operations.conversations.routes import route_place_kind
    from tai42_skeleton.operations.presets.place import preset_place_kind
    from tai42_skeleton.operations.sessions.template_place import agent_template_place_kind

    register_conversion_place_kind(agent_template_place_kind())
    register_conversion_place_kind(preset_place_kind())
    register_conversion_place_kind(route_place_kind())
