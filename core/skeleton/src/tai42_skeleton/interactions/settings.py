"""``INTERACTIONS_*`` config for the ask capability.

Settings are co-located with the impl and de-mixed: the Redis connection is a
field composed from the kit connection shape (not a base the feature config
extends), so the feature settings declare only feature fields. Connection values
read from the ``INTERACTIONS_REDIS_*`` env; feature values from ``INTERACTIONS_*``.
"""

from typing import ClassVar

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_skeleton.settings.public_base_url import public_base_url_settings


class InteractionsRedisSettings(RedisConnectionSettings):
    """Per-deploy Redis holding the group streams, state hashes, pending index, reply channels, events tail.

    Connection values come from the ``INTERACTIONS_REDIS_*`` env (``INTERACTIONS_REDIS_URL`` ...), or the
    shared ``TAI_DEFAULT_REDIS_URL``; absent = the interactions store is unconfigured and the feature
    answers OFF.
    """

    model_config = SettingsConfigDict(env_prefix="INTERACTIONS_")
    env_prefix_owned: ClassVar[bool] = True

    redis_url: str | None = Field(
        default=None,
        description=(
            "Redis URL of the interactions store; unset falls back to TAI_DEFAULT_REDIS_URL, and with neither set "
            "interactions are switched off."
        ),
    )
    redis_max_connections: int | None = Field(
        default=10,
        description=(
            "Most open connections to the interactions Redis; TAI_DEFAULT_REDIS_MAX_CONNECTIONS applies when unset."
        ),
    )

    # The two blocking commands (BLPOP, keepalive XREAD) open their connection without
    # ``socket_timeout`` and take an outer bound instead (``blocking_grace_seconds``).
    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the interactions Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one interactions Redis command may wait for its reply before the operation fails.",
    )


class InteractionsSettings(TaiBaseSettings):
    """Interactions feature settings: the Redis connection plus the ask/answer budgets and limits."""

    model_config = SettingsConfigDict(env_prefix="INTERACTIONS_")
    env_prefix_owned: ClassVar[bool] = True

    redis: InteractionsRedisSettings = Field(default_factory=InteractionsRedisSettings)

    key_prefix: str = Field(
        default="interactions:", description="Prefix of every Redis key the interactions store writes."
    )

    answer_timeout_seconds: int = Field(
        default=3600,
        gt=0,
        description="Seconds a question waits for its answer before it fails, unless the call sets its own wait.",
    )

    # A non-positive TTL would delete keys on write.
    idle_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description=(
            "Seconds a group of questions with nothing open is kept before it expires, refreshed by each new "
            "question; also how long a parked question stays resolvable past its deadline."
        ),
    )

    callback_max_body_bytes: int = Field(
        default=65536,
        gt=0,
        description=(
            "Largest request body, in bytes, the answer and callback endpoints read; a larger one is refused with 413."
        ),
    )

    max_concurrent: int | None = Field(
        default=1000,
        gt=0,
        description="Most questions to people open at once across the platform; a new one past it is refused.",
    )

    max_concurrent_caller: int | None = Field(
        default=10000,
        gt=0,
        description=(
            "Most questions back to the calling program open at once, finished runs' waiting results included; "
            "a new question past it is refused, a waiting result never is."
        ),
    )

    delivery_max_attempts: int = Field(
        default=3,
        ge=1,
        description=(
            "Attempts in total to deliver one question to its channel, retries included, all within the "
            "question's own timeout; 1 makes a single attempt."
        ),
    )

    delivery_retry_backoff_seconds: float = Field(
        default=1.0,
        gt=0,
        description=(
            "Base wait in seconds between delivery attempts, doubled after each one, or the channel's own "
            "longer retry-after."
        ),
    )

    blocking_grace_seconds: float = Field(
        default=5,
        gt=0,
        description=(
            "Seconds past a blocking Redis read's own wait window after which its connection is treated as "
            "stalled and the read fails."
        ),
    )

    expiry_reaper_interval_seconds: float = Field(
        default=30,
        gt=0,
        description=(
            "Seconds between passes that expire overdue parked questions and redeliver due work, so how late "
            "past its deadline a parked question may be resolved."
        ),
    )

    redelivery_delay_seconds: float = Field(
        default=30,
        gt=0,
        description=(
            "Seconds before work that may still be running (a due resume, a cancel) is driven again, and the "
            "base of the backoff between later attempts."
        ),
    )

    reaction_deadline_seconds: float = Field(
        default=10,
        gt=0,
        description=(
            "Seconds one live reaction of an open form (its reaction tool call) may take. The call is "
            "cut 3 seconds before it (at half of a deadline under 6 seconds), so its own failure handling runs "
            "inside the deadline; the reaction then fails and the person sees the error."
        ),
        json_schema_extra={"own_of": "form"},
    )

    callback_gone_text: str = Field(
        default="Not Found",
        description=(
            "Plain-text body the public answer page shows for every link it will not serve (unknown, expired, "
            "switched off), in the end user's language; must not be blank."
        ),
    )

    callback_fault_text: str = Field(
        default="Internal Server Error",
        description=(
            "Plain-text body the public answer page shows when a stored question cannot be drawn, in the end "
            "user's language; must not be blank."
        ),
    )

    @field_validator("callback_gone_text", "callback_fault_text")
    @classmethod
    def _require_text(cls, value: str, info: ValidationInfo) -> str:
        """Refuse a blank callback page text loudly at settings load."""
        if not value.strip():
            raise ValueError(f"INTERACTIONS_{(info.field_name or '').upper()} must not be blank")
        return value


@settings_cache
def interactions_settings() -> InteractionsSettings:
    """The cached :class:`InteractionsSettings` for this process."""
    return InteractionsSettings()


# The machine-readable code + message every interactions OFF refusal carries. The
# notifications sink stores on this same Redis, so the notifications surface shares
# this feature vocabulary. Hoisted so the several raise sites read identically.
INTERACTIONS_NOT_CONFIGURED_CODE = "interactions-not-configured"
INTERACTIONS_NOT_CONFIGURED_MESSAGE = (
    "the interactions store is not configured: set INTERACTIONS_REDIS_URL (or TAI_DEFAULT_REDIS_URL)"
)


def callback_url_prefix() -> str | None:
    """The absolute prefix every minted callback URL starts with; ``None`` while ``TAI_PUBLIC_BASE_URL`` is unset.

    The one owner of the callback URL's shape: the mint appends the ticket to it, and every
    component that POSTs to a stored callback URL pins it against it.
    """
    base = public_base_url_settings().base_url
    if base is None:
        return None
    return f"{base}/api/interactions/callback/"


def interactions_store_configured() -> bool:
    """Whether this deployment configures the interactions Redis store at all.

    Read from the cached :func:`interactions_settings`, the SAME settings the store connects
    with (its own ``INTERACTIONS_REDIS_*`` env or the shared ``TAI_DEFAULT_REDIS_URL``),
    re-read on every config reload. A set ``redis_url`` signals the store is wired up;
    without one, the interactions and internal-notifications surfaces answer OFF rather
    than reaching for an absent Redis.
    """
    return bool(interactions_settings().redis.redis_url)


def readiness_targets() -> list[ReadinessTarget]:
    """The interactions Redis, when one is configured."""
    redis = interactions_settings().redis
    return [ReadinessTarget("interactions", RedisClient, redis)] if redis.redis_url else []
