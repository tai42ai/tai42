"""Conversation-bridge settings: the bridge's Redis connection, its limits and leases, and its key prefix."""

from typing import ClassVar

from pydantic import Field, field_validator, model_validator
from pydantic.config import JsonDict
from pydantic_settings import SettingsConfigDict
from tai42_contract.access_control.identity import ReadinessTarget
from tai42_kit.clients import RedisConnectionSettings
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import TaiBaseSettings, settings_cache

from tai42_skeleton.conversations.keyspace import ConversationsKeyspace

# The mark of a field a conversation route may set its own value for.
_OWN_OF_A_CONVERSATION_ROUTE: JsonDict = {"own_of": "conversation route"}


class ConversationsRedisSettings(RedisConnectionSettings):
    """Redis connection for the conversation bridge (``CONVERSATIONS_REDIS_*`` env).

    With no ``redis_url`` there is no durable store and every routing operation refuses.
    """

    model_config = SettingsConfigDict(env_prefix="CONVERSATIONS_")

    socket_connect_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds a connect to the conversations Redis may take before the operation fails.",
    )
    socket_timeout: float | None = Field(
        default=5,
        gt=0,
        description="Seconds one conversations Redis command may wait for its reply before the operation fails.",
    )


class ConversationsSettings(TaiBaseSettings):
    """Conversation-bridge configuration (``CONVERSATIONS_*`` env).

    Without ``CONVERSATIONS_REDIS_URL`` there is no durable store and every routing operation refuses
    with a loud 501. The ``CONVERSATIONS_`` prefix is owned: an env name under it that no
    conversations setting declares is refused.
    """

    model_config = SettingsConfigDict(
        env_prefix="CONVERSATIONS_",
        frozen=True,
    )
    env_prefix_owned: ClassVar[bool] = True

    redis: ConversationsRedisSettings = Field(default_factory=ConversationsRedisSettings)

    prefix: str = Field(
        default="conversations", description="Prefix of every Redis key the conversation bridge writes."
    )

    # -- Turn-engine bounds --------------------------------------------------

    max_concurrent_turns: int = Field(
        default=10,
        gt=0,
        description="Most conversation turns one worker runs at once, across all threads.",
    )

    thread_queue_depth: int = Field(
        default=20,
        gt=0,
        description="Most messages waiting in one thread's queue; a message past it is refused.",
    )

    per_address_turns_per_hour: int = Field(
        default=20,
        gt=0,
        description=(
            "Turns one client address may start per rolling hour. A person's reactions are counted apart from their "
            "messages, each at this limit."
        ),
    )

    deferred_turns_per_hour: int = Field(
        default=120,
        gt=0,
        description=(
            "Turns the deferred calls of pending saves may start in one conversation per rolling hour, counted "
            "apart from the hourly turns of its participants and callers."
        ),
    )

    address_bucket_max_entries: int = Field(
        default=50_000,
        gt=0,
        description=(
            "Most hourly-limit buckets (client addresses, callers and conversations) one worker tracks; past it "
            "the oldest are dropped. A person's reactions are counted in a bucket apart from their messages', each at "
            "the limit."
        ),
    )

    sync_wait_max_seconds: int = Field(
        default=120,
        gt=0,
        description=(
            "Longest wait in seconds the API may hold a request for its answer before it replies 202 and answers by "
            "callback."
        ),
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    intake_claim_lease_seconds: int = Field(
        default=120,
        gt=0,
        description=(
            "Seconds a running turn's claim on its incoming message stays valid without a refresh; a lapsed claim is "
            "taken over and failed."
        ),
    )

    intake_claim_refresh_seconds: int = Field(
        default=30,
        gt=0,
        description=(
            "Seconds between refreshes of a running turn's claim on its incoming message; must be below the claim "
            "lease."
        ),
    )

    thread_lease_seconds: int = Field(
        default=120,
        gt=0,
        description=(
            "Seconds a worker's hold on a thread stays valid without a refresh; only after it lapses may another "
            "worker take the thread."
        ),
    )

    thread_lease_refresh_seconds: int = Field(
        default=30,
        gt=0,
        description="Seconds between refreshes of a worker's hold on a thread; must be below the thread lease.",
    )

    overlap_cancel_poll_seconds: float = Field(
        default=0.5,
        gt=0,
        description=(
            "Seconds between checks, while a turn runs, for a newer message that cancels it; must be below the thread "
            "lease."
        ),
    )

    sync_door_wait_seconds: float = Field(
        default=30,
        gt=0,
        description=(
            "Seconds an operator action on a thread (a send, a delete) waits for the thread to be free before it is "
            "refused with 503."
        ),
    )

    working_signal_max_seconds: float = Field(
        default=180.0,
        ge=0,
        description=(
            "Longest stretch in seconds the typing indicator is shown while waiting for a reply; 0 turns the indicator "
            "off."
        ),
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    working_signal_refresh_margin_seconds: float = Field(
        default=5.0,
        gt=0,
        description=(
            "Seconds before a channel's typing indicator lapses that it is refreshed; capped at half the indicator's "
            "lifetime."
        ),
    )

    # -- Delivery bounds -----------------------------------------------------

    delivery_max_attempts: int = Field(
        default=8,
        gt=0,
        description="Attempts to deliver an answer before it is marked failed.",
    )

    delivery_backoff_base_seconds: float = Field(
        default=60,
        gt=0,
        description=(
            "Seconds before the first delivery retry; each later retry waits twice as long, up to the backoff maximum."
        ),
    )
    delivery_backoff_max_seconds: float = Field(
        default=900,
        gt=0,
        description="Longest wait in seconds between two delivery retries.",
    )

    delivery_claim_lease_seconds: int = Field(
        default=120,
        gt=0,
        description=(
            "Seconds a delivery worker's claim on an answer stays valid without a refresh; after it lapses the answer "
            "may be taken over. An unsent answer this old is also sent by the sweep or a restart."
        ),
    )

    delivery_send_timeout_seconds: float = Field(
        default=60,
        gt=0,
        description=(
            "Seconds one send to a channel may take; together with the receipt wait it must be below the delivery "
            "claim lease."
        ),
    )

    delivery_receipt_wait_seconds: float = Field(
        default=3,
        gt=0,
        description=(
            "Seconds a send waits for the previous message's delivery receipt on a channel that reports receipts; then "
            "it sends anyway with a warning."
        ),
    )

    delivery_receipt_poll_seconds: float = Field(
        default=0.1,
        gt=0,
        description="Seconds between checks for a delivery receipt while a send waits; must be below the receipt wait.",
    )

    delivery_callback_timeout_seconds: float = Field(
        default=15,
        gt=0,
        description=(
            "Seconds one answer callback POST to an API caller may take; must be below the delivery claim lease."
        ),
    )

    delivery_sweep_interval_seconds: int = Field(
        default=60,
        gt=0,
        description="Seconds between passes that pick up stalled deliveries.",
    )

    delivery_grace_seconds: int = Field(
        default=3600,
        gt=0,
        description=(
            "Seconds an answer sent without confirmation waits for the delivery receipts of its messages before it is "
            "counted delivered."
        ),
    )

    max_message_chars: dict[str, int] = Field(
        default_factory=dict,
        description=(
            'Longest message, in characters, per channel name as a JSON object, for example {"slack": 3000}; '
            "an answer is split to fit. An entry overrides the channel's own limit; empty uses each channel's."
        ),
    )

    max_outbound_chunks: int = Field(
        default=10,
        gt=0,
        description=(
            "Most channel messages one answer may be split into; a longer answer is refused with an error reply."
        ),
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    # -- Retention / idempotency TTLs ----------------------------------------

    inbound_dedupe_ttl_seconds: int = Field(
        default=48 * 3600,
        gt=0,
        description="Seconds an incoming channel message id is remembered so a redelivered copy is ignored.",
    )

    answer_retention_ttl_seconds: int = Field(
        default=30 * 86400,
        gt=0,
        description="Seconds a finished answer record is kept.",
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    pair_code_ttl_seconds: int = Field(
        default=900,
        gt=0,
        description="Seconds a pairing code stays valid before it expires unused.",
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    owed_greeting_ttl_seconds: int = Field(
        default=86400,
        gt=0,
        description=(
            "Seconds a first-contact greeting without a pairing code waits for the thread's first reply to carry it."
        ),
        json_schema_extra=_OWN_OF_A_CONVERSATION_ROUTE,
    )

    # -- Redeem brute-force backoff ------------------------------------------
    #
    # A failures-only throttle on the pair-code REDEEM path (per target + the door's
    # accountable party): a valid redeem clears the counter, so an honest user is never
    # blocked, while a source that keeps submitting INVALID codes is locked out with capped
    # exponential backoff — a throttled attempt returns the SAME uniform invalid-code
    # reply (no oracle). The defaults allow a few honest fat-finger retries before the
    # backoff begins and cap the lock at the pair-code TTL; both are deployment-tunable.

    redeem_backoff_threshold: int = Field(
        default=5,
        gt=0,
        description=(
            "Invalid pairing-code attempts in a row from one source before it is slowed down with growing waits."
        ),
    )

    redeem_backoff_cap_seconds: int = Field(
        default=900,
        gt=0,
        description=(
            "Longest lockout in seconds after invalid pairing-code attempts; the failure count resets after this long "
            "without one."
        ),
    )

    @field_validator("max_message_chars")
    @classmethod
    def _split_caps_are_positive(cls, value: dict[str, int]) -> dict[str, int]:
        """Refuse a non-positive cap at startup: a send can never be split against one."""
        invalid = {name: cap for name, cap in value.items() if cap <= 0}
        if invalid:
            raise ValueError(f"CONVERSATIONS_MAX_MESSAGE_CHARS entries must be positive, got {invalid}")
        return value

    @model_validator(mode="after")
    def _refresh_stays_under_the_intake_lease(self) -> "ConversationsSettings":
        """Refuse a refresh interval at or above the intake lease.

        A live turn's lease would lapse between heartbeats and the intake re-drive would reap it.
        """
        if self.intake_claim_refresh_seconds >= self.intake_claim_lease_seconds:
            raise ValueError(
                f"CONVERSATIONS_INTAKE_CLAIM_REFRESH_SECONDS ({self.intake_claim_refresh_seconds}) must be below "
                f"CONVERSATIONS_INTAKE_CLAIM_LEASE_SECONDS ({self.intake_claim_lease_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _refresh_stays_under_the_thread_lease(self) -> "ConversationsSettings":
        """Refuse a refresh interval at or above the thread lease.

        A live turn's lease would lapse between heartbeats and another worker would fork its checkpoint.
        """
        if self.thread_lease_refresh_seconds >= self.thread_lease_seconds:
            raise ValueError(
                f"CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS ({self.thread_lease_refresh_seconds}) must be below "
                f"CONVERSATIONS_THREAD_LEASE_SECONDS ({self.thread_lease_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _cancel_poll_stays_under_the_thread_lease(self) -> "ConversationsSettings":
        """Refuse an overlap-cancel poll interval at or above the thread lease.

        The cancel marker carries the thread lease as its TTL, so a poll interval that long could let
        the marker naming a newer message expire before the watcher next reads it, leaving a
        ``running="cancel"`` turn that should have been cancelled running to completion.
        """
        if self.overlap_cancel_poll_seconds >= self.thread_lease_seconds:
            raise ValueError(
                f"CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS ({self.overlap_cancel_poll_seconds}) must be below "
                f"CONVERSATIONS_THREAD_LEASE_SECONDS ({self.thread_lease_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _send_timeout_stays_under_the_delivery_lease(self) -> "ConversationsSettings":
        """Refuse a send timeout plus receipt wait at or above the delivery lease.

        Between two refreshes of the claim covering a send — the claim before a chunk, and every
        receipt hold inside it — at most one hold and the medium's bound can elapse; past the lease a
        second worker could claim the record and send the same chunk.
        """
        if self.delivery_send_timeout_seconds + self.delivery_receipt_wait_seconds >= self.delivery_claim_lease_seconds:
            raise ValueError(
                f"CONVERSATIONS_DELIVERY_SEND_TIMEOUT_SECONDS ({self.delivery_send_timeout_seconds}) plus "
                f"CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS ({self.delivery_receipt_wait_seconds}) must be below "
                f"CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS ({self.delivery_claim_lease_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _receipt_poll_stays_under_the_receipt_wait(self) -> "ConversationsSettings":
        """Refuse a receipt poll at or above the receipt wait.

        With such a poll a hold re-reads the flags only at its deadline, so an early receipt cannot release the send
        early.
        """
        if self.delivery_receipt_poll_seconds >= self.delivery_receipt_wait_seconds:
            raise ValueError(
                f"CONVERSATIONS_DELIVERY_RECEIPT_POLL_SECONDS ({self.delivery_receipt_poll_seconds}) must be below "
                f"CONVERSATIONS_DELIVERY_RECEIPT_WAIT_SECONDS ({self.delivery_receipt_wait_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _callback_timeout_stays_under_the_delivery_lease(self) -> "ConversationsSettings":
        """Refuse a callback timeout at or above the delivery lease.

        A POST could then still be in flight after the sweep re-claimed the record, and both workers
        would POST it.
        """
        if self.delivery_callback_timeout_seconds >= self.delivery_claim_lease_seconds:
            raise ValueError(
                f"CONVERSATIONS_DELIVERY_CALLBACK_TIMEOUT_SECONDS ({self.delivery_callback_timeout_seconds}) must be "
                f"below CONVERSATIONS_DELIVERY_CLAIM_LEASE_SECONDS ({self.delivery_claim_lease_seconds})"
            )
        return self

    @property
    def in_memory(self) -> bool:
        """Whether the bridge runs without a durable store (no ``redis_url`` configured)."""
        return not self.redis.redis_url

    @property
    def keyspace(self) -> ConversationsKeyspace:
        """The Redis keys the bridge reads and writes, under this :attr:`prefix`."""
        return ConversationsKeyspace(self.prefix)


@settings_cache
def conversations_settings() -> ConversationsSettings:
    """The cached :class:`ConversationsSettings` for this process, re-read on every settings reset."""
    return ConversationsSettings()


def readiness_targets() -> list[ReadinessTarget]:
    """The conversation-bridge Redis, unless the bridge runs without a durable store."""
    conversations = conversations_settings()
    return [] if conversations.in_memory else [ReadinessTarget("conversations", RedisClient, conversations.redis)]
