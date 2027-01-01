"""The platform's own media claiming record kinds, registered with the ingest's claim rule at startup and reload."""

from __future__ import annotations

from tai42_skeleton.interactions.media_claims import ClaimingKind, register_claiming_kind


def register_platform_claiming_kinds() -> None:
    """Register each platform record kind that claims media with its reader."""
    from tai42_skeleton.conversations.media_meta import CONVERSION_MEDIA_KIND, file_names_result
    from tai42_skeleton.conversations.settings import conversations_settings
    from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND, record_names_media
    from tai42_skeleton.operations.hooks import hook_names_media
    from tai42_skeleton.operations.schedules import schedule_names_media
    from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND, input_names_media

    register_claiming_kind(ClaimingKind(name=INPUT_MEDIA_KIND, names_media=input_names_media, retention_seconds=None))
    register_claiming_kind(ClaimingKind(name="schedule", names_media=schedule_names_media, retention_seconds=None))
    register_claiming_kind(ClaimingKind(name="hook", names_media=hook_names_media, retention_seconds=None))
    register_claiming_kind(
        ClaimingKind(name=CONVERSION_MEDIA_KIND, names_media=file_names_result, retention_seconds=None)
    )
    register_claiming_kind(
        ClaimingKind(
            name=ROUTE_RECORD_MEDIA_KIND,
            names_media=record_names_media,
            retention_seconds=conversations_settings().answer_retention_ttl_seconds,
        )
    )
