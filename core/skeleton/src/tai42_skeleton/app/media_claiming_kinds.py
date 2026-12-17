"""The platform's own media claiming record kinds, registered with the ingest's claim rule at startup and reload."""

from __future__ import annotations

from tai42_skeleton.interactions.media_claims import ClaimingKind, register_claiming_kind


def register_platform_claiming_kinds() -> None:
    """Register each platform record kind that claims media with its reader: the session input."""
    from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND, input_names_media

    register_claiming_kind(ClaimingKind(name=INPUT_MEDIA_KIND, names_media=input_names_media, retention_seconds=None))
