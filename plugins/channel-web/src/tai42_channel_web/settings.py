"""Web chat channel settings.

A ``TaiBaseSettings`` subclass reading the ``CHANNEL_WEB_`` env group through
accessors cached by ``tai42_kit.settings.settings_cache`` (dropped on a soft
restart). This channel holds no vendor secret: its chat routes are public and
authenticate the visitor by the session cookie alone, and the only backing store
is a plugin-owned Redis (``CHANNEL_WEB_REDIS_URL`` etc., falling back per-field
to the shared ``TAI_DEFAULT_*`` namespace).
"""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic.config import JsonDict
from pydantic_settings import SettingsConfigDict
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.settings import TaiBaseSettings, settings_cache

# The mark of a field a web chat may set its own value for.
_OWN_OF_A_WEB_CHAT: JsonDict = {"own_of": "web chat"}


class WebSettings(TaiBaseSettings):
    """The ``CHANNEL_WEB_`` env settings group for the web channel."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WEB_")

    transcript_max_entries: int = Field(
        default=1000,
        gt=0,
        description=(
            "Most entries a conversation's replay transcript keeps; older entries are dropped. The full record of a "
            "conversation is kept elsewhere."
        ),
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
    )
    backlog_batch_entries: int = Field(
        default=200, gt=0, description="Transcript entries read at a time when a reconnecting page replays the backlog."
    )
    transcript_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description="Seconds a transcript lives after its last new entry before it is deleted.",
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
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
        description=(
            "Seconds between keepalive frames on a live stream; also the longest one wait for new entries. "
            "The page counts a stream silent for three of these as lost and reconnects."
        ),
    )
    session_cookie_secure: bool = Field(
        default=True,
        description=(
            "Whether the visitor session cookies, one per chat, are marked Secure (named "
            "__Host-tai_web_session.<chat id> at /). Set false only where the page is served over plain http; there a "
            "Secure cookie is never stored and each request starts a new session."
        ),
    )
    session_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description=(
            "Seconds a visitor session lives; renewed each time the visitor comes back. A session may outlive its "
            "transcript."
        ),
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
    )
    session_pending_ttl_seconds: int = Field(
        default=600,
        gt=0,
        description=(
            "Seconds a new visitor session lives until its cookie first comes back; then it gets the full session "
            "lifetime."
        ),
    )
    max_answer_retries: int = Field(
        default=5,
        gt=0,
        description="Times a visitor may answer one question again after their answer was refused, failed or lost.",
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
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
    page_title: str = Field(
        default="Chat",
        description="Title of the chat page, shown to visitors.",
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
    )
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
        description=(
            "Wrong entry codes one client may present on a gated chat per window; at the cap every code is refused "
            "until the window passes."
        ),
    )
    entry_throttle_window_seconds: int = Field(
        default=300, gt=0, description="Length in seconds of the window wrong entry codes are counted in."
    )
    max_attachments_per_message: int = Field(
        default=10,
        gt=0,
        description=(
            "Most attachments one visitor message may carry. The size limits are the MEDIA_INGEST_* settings, or the "
            "chat's own."
        ),
        json_schema_extra=_OWN_OF_A_WEB_CHAT,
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
    """Connection for the plugin-owned store (``CHANNEL_WEB_REDIS_URL`` etc.)."""

    model_config = SettingsConfigDict(env_prefix="CHANNEL_WEB_")


@settings_cache
def web_redis_settings() -> WebRedisSettings:
    """The cached Redis settings of the plugin-owned store."""
    return WebRedisSettings()


def store_configured() -> bool:
    """Whether the plugin-owned store is configured on this deployment."""
    return bool(web_redis_settings().redis_url)
