"""The per-identity settings store: one web chat's own settings, one record per web route."""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator, model_validator
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.settings import own_model_of

from tai42_channel_web.settings import WebSettings
from tai42_channel_web.store.route_records import RouteRecords


class WebChatSettings(
    own_model_of(
        WebSettings,
        (
            "page_title",
            "transcript_ttl_seconds",
            "transcript_max_entries",
            "session_ttl_seconds",
            "max_answer_retries",
            "max_attachments_per_message",
        ),
    )
):
    """The settings a web chat may set its own value of; a stored record sets at least one."""

    media: MediaIngestOwn | None = Field(
        default=None, description="The largest files, and the file types, the chat's visitors may upload."
    )

    @field_validator("media")
    @classmethod
    def _empty_media_sets_nothing(cls, media: MediaIngestOwn | None) -> MediaIngestOwn | None:
        return media if media is not None and media.model_dump(exclude_none=True) else None

    @model_validator(mode="after")
    def _sets_something(self) -> WebChatSettings:
        if not settings_payload(self):
            raise ValueError("the settings set at least one value; clear them to use the installation's")
        return self


class ChatSettingsRecordError(Exception):
    """A stored settings record does not parse as :class:`WebChatSettings`.

    The record is only written through the model, so one that fails it was written by something
    else; it is refused loudly, never read as the installation's settings.
    """


def settings_payload(settings: WebChatSettings) -> dict[str, Any]:
    """The settings as stored, exported and answered: every set member, nothing unset."""
    return settings.model_dump(mode="json", exclude_none=True)


_SETTINGS = RouteRecords(
    noun="settings",
    prefix="channel:web:settings:",
    model=WebChatSettings,
    payload=settings_payload,
    error=ChatSettingsRecordError,
)

get_chat_settings = _SETTINGS.get
set_chat_settings = _SETTINGS.set
clear_chat_settings = _SETTINGS.clear
list_chat_settings = _SETTINGS.list
