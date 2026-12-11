"""Web chat channel settings.

A ``TaiBaseSettings`` subclass reading the ``CHANNEL_WEB_`` env group through
accessors cached by ``tai42_kit.settings.settings_cache`` (dropped on a soft
restart). This channel holds no vendor secret: its doors are public and
authenticate the visitor by the session cookie alone, and the only backing store
is a plugin-owned Redis holding the session registrations, the transcripts, and
the pending-question records (``CHANNEL_WEB_REDIS_URL`` etc., falling back
per-field to the shared ``TAI_DEFAULT_*`` namespace).
"""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache


class WebSettings(TaiBaseSettings):
    """The ``CHANNEL_WEB_`` env settings group for the web channel."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WEB_")

    http_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Longest one forward of a visitor's answer to the platform may take, in seconds.",
    )
    transcript_max_entries: int = Field(
        default=1000,
        gt=0,
        description=(
            "Most entries a conversation's replay transcript keeps; older entries are dropped. The full record of a "
            "conversation is kept elsewhere."
        ),
    )
    backlog_batch_entries: int = Field(
        default=200, gt=0, description="Transcript entries read at a time when a reconnecting page replays the backlog."
    )
    transcript_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description="Seconds a transcript lives after its last new entry before it is deleted.",
    )
    blocking_grace_seconds: float = Field(
        default=5.0,
        gt=0,
        description=(
            "Extra seconds, beyond the keepalive window, a live stream waits on Redis before it fails as stalled."
        ),
    )
    keepalive_seconds: int = Field(
        default=15,
        ge=1,
        description="Seconds between keepalive frames on a live stream; also the longest one wait for new entries.",
    )
    session_cookie_secure: bool = Field(
        default=True,
        description=(
            "Whether the visitor session cookie is marked Secure (named __Host-tai_web_session at /). Set false only "
            "where the page is served over plain http; there a Secure cookie is never stored and each request starts a "
            "new session."
        ),
    )
    session_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description=(
            "Seconds a visitor session lives; renewed each time the visitor comes back. A session may outlive its "
            "transcript."
        ),
    )
    session_pending_ttl_seconds: int = Field(
        default=600,
        gt=0,
        description=(
            "Seconds a new visitor session lives until its cookie first comes back; then it gets the full session "
            "lifetime."
        ),
    )
    max_answer_restores: int = Field(
        default=5,
        gt=0,
        description=(
            "Times one question may be put back for another try after forwarding its answer was refused or failed; "
            "then it is dropped."
        ),
    )
    max_body_bytes: int = Field(
        default=65536,
        gt=0,
        description=(
            "Largest request body in bytes the visitor message and answer endpoints accept; a larger one is refused "
            "with 413."
        ),
    )
    max_streams_per_visitor: int = Field(
        default=4,
        gt=0,
        description="Most live streams one visitor may hold open in each worker process; over it is refused with 503.",
    )
    max_streams_total: int = Field(
        default=500,
        gt=0,
        description="Most live streams each worker process holds open in total; over it is refused with 503.",
    )
    page_title: str = Field(default="Chat", description="Title of the chat page, shown to visitors.")
    store_off_title: str = Field(
        default="Chat is unavailable", description="Heading of the page shown when the chat has no store configured."
    )
    store_off_text: str = Field(
        default="This chat is not switched on. Please contact the site owner.",
        description="Text of the page shown when the chat has no store configured.",
    )
    entry_attempts_per_window: int = Field(
        default=10,
        gt=0,
        description="Entry-code tries one client may make on a gated chat per window; more are refused.",
    )
    entry_throttle_window_seconds: int = Field(
        default=300, gt=0, description="Length in seconds of the window entry-code tries are counted in."
    )
    max_attachments_per_message: int = Field(
        default=10,
        gt=0,
        description="Most attachments one visitor message may carry. The size limits are the MEDIA_INGEST_* settings.",
    )

    @field_validator("store_off_title", "store_off_text")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must be a non-blank text: it is the page a visitor reads")
        return value


@settings_cache
def web_settings() -> WebSettings:
    """The cached web channel settings."""
    return WebSettings()


class WebRedisSettings(RedisConnectionSettings):
    """Connection for the plugin-owned transcript store (``CHANNEL_WEB_REDIS_URL`` etc.)."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WEB_")


@settings_cache
def web_redis_settings() -> WebRedisSettings:
    """The cached web transcript-store Redis settings."""
    return WebRedisSettings()
