"""LLM + context-middleware settings, co-located with the llm impl.

``api_key`` is a ``SecretStr``, so it stays masked in repr/logs/tracebacks. It is
consumed as one ``model_dump -> **kwargs -> get_llm/get_embedding`` bundle; those
builders unwrap any ``SecretStr`` kwarg at their seam, so the plaintext is
revealed from the unwrap onward (the JSON cache key and provider construction) —
masked everywhere upstream of that seam. The LangGraph ``checkpoint_conn_string``
/ ``store_conn_string`` stay opaque connection URLs (addresses, not discrete
secrets); they default to ``None`` and are resolved per provider at the
checkpoint/store call sites, falling back to the shared connection settings when
left unset. A set conn string takes its identity from the string alone and its
connection behaviour (retry, timeouts) from its own namespace:
:class:`LlmStoreConnectionOptions` / :class:`LlmCheckpointConnectionOptions`.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import SettingsConfigDict
from tai42_contract.template import TemplatedText

from tai42_kit.clients.settings import PostgresConnectionOptions, RedisConnectionOptions
from tai42_kit.settings import ReloadClass, TaiBaseSettings, settings_cache

ContextOverflowMethod = Literal["trimming", "summarization", "context_editing"]


class TrimmingMiddlewareSettings(TaiBaseSettings):
    """Behavior of the trimming context-overflow strategy.

    ``max_tokens`` bounds the outgoing request. The per-run system prompt is
    graph configuration (never message state): with ``include_system=True`` its
    tokens count against ``max_tokens`` — the history is trimmed to the budget
    minus the prompt — while ``include_system=False`` scopes the budget to the
    history alone.
    """

    model_config = SettingsConfigDict(env_prefix="TRIMMING_MIDDLEWARE_")

    strategy: Literal["first", "last"] = "last"
    max_tokens: int = 5000
    include_system: bool = True
    allow_partial: bool = False
    end_on: str | Sequence[str] | None = None
    start_on: str | Sequence[str] | None = None


class ContextOverflowSettings(TaiBaseSettings):
    """Selects how the conversation is reduced when it grows past the limit.

    ``methods`` may list one or more strategies (parsed as JSON from the env
    var, e.g. ``CONTEXT_OVERFLOW_METHODS=["context_editing","summarization"]``).
    Multiple strategies are applied in a fixed order (cheap structural edits
    before LLM summarization). ``trimming`` is destructive (drops whole
    messages) so it cannot be combined with strategies that depend on that
    history surviving.
    """

    model_config = SettingsConfigDict(env_prefix="CONTEXT_OVERFLOW_")

    methods: list[ContextOverflowMethod] = ["trimming"]  # noqa: RUF012

    @field_validator("methods")
    @classmethod
    def _normalize_methods(cls, value: list[str]) -> list[str]:
        # Silently normalize harmless input: drop duplicates (order-preserving).
        # An empty list is allowed and means "no context management".
        deduped: list[str] = []
        for method in value:
            if method not in deduped:
                deduped.append(method)
        # Genuine conflict, not normalizable: trimming deletes whole messages,
        # discarding the history the other strategies need -> surface it.
        if "trimming" in deduped and len(deduped) > 1:
            raise ValueError(
                "'trimming' cannot be composed with other methods: it drops whole "
                "messages, discarding the history the other strategies operate on"
            )
        return deduped


class SummarizationMiddlewareSettings(TaiBaseSettings):
    """Behavior of the summarization context-overflow strategy."""

    model_config = SettingsConfigDict(env_prefix="SUMMARIZATION_MIDDLEWARE_")

    trigger_tokens: int = 5000  # summarize once history crosses this many tokens
    keep_messages: int = 20  # most recent messages kept verbatim
    trim_tokens_to_summarize: int = 4000  # cap on what is fed into the summary call
    # None -> built-in default prompt. A set value is a templated text (inline content or a
    # stored id, plus render kwargs), rendered where the middleware is built.
    summary_prompt: TemplatedText | None = None


class ContextEditingSettings(TaiBaseSettings):
    """Behavior of the context-editing strategy (clears stale tool outputs).

    Mirrors LangChain's ``ClearToolUsesEdit`` (Anthropic-style context editing):
    once the history crosses ``trigger_tokens`` the oldest tool results are
    replaced with a placeholder, preserving the ``keep_tool_results`` most
    recent ones.
    """

    model_config = SettingsConfigDict(env_prefix="CONTEXT_EDITING_")

    trigger_tokens: int = 100_000  # token count that triggers clearing
    keep_tool_results: int = 3  # most recent tool results preserved
    clear_at_least: int = 0  # minimum tokens to reclaim per run
    clear_tool_inputs: bool = False  # also clear the originating tool-call args
    exclude_tools: Sequence[str] = ()  # tool names never cleared


class EmbeddingSettings(TaiBaseSettings):
    """Provider-agnostic embedding-model configuration read from the ``EMBEDDING_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="EMBEDDING_")

    # What each provider's embedding builder (``llm/embedding.py``) does with a setting; one it cannot
    # carry is refused at build, naming it.
    model: str = "text-embedding-3-small"  # Required by all providers
    base_url: str | None = None  # OpenAI, Mistral (its endpoint), Google, Ollama; refused by HuggingFace
    api_key: SecretStr | None = None  # OpenAI, Mistral, Google, Ollama (bearer header), HuggingFace (hub token)
    api_version: str | None = None  # Google (API version path segment); refused by the others
    timeout: int | None = None  # OpenAI, Mistral, Ollama; refused by Google and HuggingFace
    user_agent: str | None = None  # OpenAI, Google (request header); refused by the others
    task: str | None = None  # No embedding builder carries it; refused by every provider
    model_kwargs: dict[str, Any] | None = None  # OpenAI (call parameters), HuggingFace (loader parameters)


class ClassifierSettings(TaiBaseSettings):
    """Provider-agnostic classifier-model configuration read from the ``CLASSIFIER_`` env namespace.

    The four fields are the classifier provider constructor's arguments; they are
    consumed as one ``model_dump -> **kwargs -> get_classifier`` bundle. A ``None``
    is dropped before it reaches the provider (``with_fallbacks`` dumps
    ``exclude_none``), so an unset ``api_key`` falls through to the provider's own
    credential resolution and its loud error when none is available.
    """

    model_config = SettingsConfigDict(env_prefix="CLASSIFIER_")

    model: str = "jev-latest"
    base_url: str | None = None
    api_key: SecretStr | None = None
    timeout: int | None = None


class LLMSettings(TaiBaseSettings):
    """Provider-agnostic chat-model configuration read from the ``LLM_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="LLM_")
    # What each provider's chat builder (``llm/models.py``) does with a setting; one it cannot carry is
    # refused at build, naming it.
    model: str = "gpt-4o"  # Common to all
    temperature: float | None = None  # Sent to the provider only when configured
    max_tokens: int | None = None  # Sent by every provider (Ollama as num_predict)
    timeout: int | None = None  # Applied by every provider's HTTP client
    base_url: str | None = None  # The provider's API base URL (HuggingFace: a served endpoint)
    api_key: SecretStr | None = None  # Every hosted provider; Ollama as a bearer header
    api_version: str | None = None  # Google (API version path segment), Mistral (request body); refused by the others
    top_p: float | None = None  # Sent by every provider
    top_k: int | None = None  # Anthropic, Mistral, Google, Ollama; refused by OpenAI, xAI, HuggingFace
    n: int | None = None  # OpenAI, xAI, Mistral, Google, HuggingFace; refused by Anthropic, Ollama
    # The LangChain cross-provider reasoning-effort field (ChatAnthropic, ChatOpenAI,
    # ChatXAI, ChatGoogleGenerativeAI all declare it). Dumped into the constructor
    # kwargs like max_tokens/temperature; the kwargs a caller passes to get_llm still
    # override. A level the model does not declare is refused loudly at get_llm against
    # its profile.
    reasoning_effort: str | None = None


class LLMProviderSettings(TaiBaseSettings):
    """Selects the LLM, embedding, checkpoint, and store provider implementations and their connection strings."""

    # ``null`` sets an optional value to ``None`` (an empty value means "unset" and keeps the default),
    # so a deployment can turn the inline checkpoint compression off or leave the shared values to the store.
    model_config = SettingsConfigDict(env_prefix="LLM_PROVIDER_", env_parse_none_str="null")
    env_prefix_owned: ClassVar[bool] = True

    llm: str = "openai"
    embedding: str = "openai"
    classifier: str = "typesafe"
    checkpoint: str = "redis"
    # None: no explicit conn string. The checkpoint store's registration falls back to
    # its default connection (a shared connection namespace) or raises naming the setting.
    checkpoint_conn_string: str | None = None
    # Retention of a checkpoint thread, in minutes. "Waiting": a thread its owner may still continue
    # (a parked run, an open conversation, any thread not marked finished); it is kept this long after
    # its last write. "Finished": a thread its owner marked finished; the checkpoint sweep deletes it
    # this long after the mark.
    checkpoint_retention_waiting_minutes: int = Field(default=10080, gt=0)
    checkpoint_retention_finished_minutes: int = Field(default=1440, gt=0)
    # A checkpoint value whose encoding exceeds this many bytes is stored compressed; ``None``
    # (``LLM_PROVIDER_CHECKPOINT_INLINE_COMPRESS_BYTES=null``) turns the compression off.
    checkpoint_inline_compress_bytes: int | None = Field(default=65536, gt=0)
    # Whether a checkpoint sub-value above checkpoint_shared_value_bytes is stored once per thread and
    # referenced. Unset (or null): on for a store that copies channel values into every checkpoint, off
    # for one that stores a channel once per version. true / false: the deployment's choice for every
    # store it opens.
    checkpoint_shared_values: bool | None = Field(
        default=None,
        description="Store large checkpoint sub-values once per thread: unset, on for a store that copies "
        "channel values into every checkpoint and off for one that stores a channel once per version; "
        "`true`/`false` set it for every store this deployment opens.",
    )
    # Where sharing is on, a sub-value whose encoding exceeds this many bytes is the unit stored once.
    checkpoint_shared_value_bytes: int = Field(
        default=65536,
        gt=0,
        description="Where large values are stored once, a sub-value whose encoding is larger than this many "
        "bytes is stored once per thread and referenced.",
    )
    store: str = "redis"
    store_conn_string: str | None = None

    @model_validator(mode="after")
    def _finished_within_waiting(self) -> Self:
        waiting = self.checkpoint_retention_waiting_minutes
        finished = self.checkpoint_retention_finished_minutes
        if finished > waiting:
            raise ValueError(
                f"LLM_PROVIDER_CHECKPOINT_RETENTION_FINISHED_MINUTES ({finished}) must not exceed "
                f"LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES ({waiting}): a finished thread is never kept "
                "longer than a waiting one"
            )
        return self


class LlmStoreConnectionOptions(RedisConnectionOptions, PostgresConnectionOptions):
    """Connection behaviour of the store opened on ``LLM_PROVIDER_STORE_CONN_STRING``.

    Read only when that conn string is set: the string is the store's whole identity,
    and these options are its retry and timeouts (the Redis ones for a Redis string,
    ``pg_retry_attempts`` for a Postgres one). With the conn string unset the store
    uses the base connection namespace, these options included.
    """

    model_config = SettingsConfigDict(env_prefix="LLM_PROVIDER_STORE_")


class LlmCheckpointConnectionOptions(RedisConnectionOptions, PostgresConnectionOptions):
    """Connection behaviour of the checkpointer opened on ``LLM_PROVIDER_CHECKPOINT_CONN_STRING``.

    Read only when that conn string is set, as :class:`LlmStoreConnectionOptions` is for
    the store.
    """

    model_config = SettingsConfigDict(env_prefix="LLM_PROVIDER_CHECKPOINT_")


class ModelReplaySettings(TaiBaseSettings):
    """Recording and replaying of model calls for tests, read from the ``MODEL_REPLAY_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="MODEL_REPLAY_")

    # Built models are cached with the mode they were built under, so the mode is the process's for its life.
    reload_class: ClassVar[ReloadClass] = "excluded"

    mode: Literal["off", "record", "replay"] = Field(
        default="off",
        description=(
            "``off`` calls the models. ``record`` answers a recorded call from its file, and makes and records "
            "any other. ``replay`` answers a recorded call and refuses any other; it makes no live call."
        ),
    )
    dir: Path | None = Field(
        default=None,
        description=(
            "The recordings directory; required unless the mode is ``off``. It holds prompts and answers verbatim."
        ),
    )

    @model_validator(mode="after")
    def _require_dir(self) -> Self:
        if self.mode != "off" and self.dir is None:
            raise ValueError(f"MODEL_REPLAY_MODE={self.mode} needs MODEL_REPLAY_DIR, the recordings directory")
        return self


@settings_cache
def trimming_middleware_settings() -> TrimmingMiddlewareSettings:
    """Return the process-wide :class:`TrimmingMiddlewareSettings`, cached after first load."""
    return TrimmingMiddlewareSettings()


@settings_cache
def context_overflow_settings() -> ContextOverflowSettings:
    """Return the process-wide :class:`ContextOverflowSettings`, cached after first load."""
    return ContextOverflowSettings()


@settings_cache
def summarization_middleware_settings() -> SummarizationMiddlewareSettings:
    """Return the process-wide :class:`SummarizationMiddlewareSettings`, cached after first load."""
    return SummarizationMiddlewareSettings()


@settings_cache
def context_editing_settings() -> ContextEditingSettings:
    """Return the process-wide :class:`ContextEditingSettings`, cached after first load."""
    return ContextEditingSettings()


@settings_cache
def llm_provider_settings() -> LLMProviderSettings:
    """Return the process-wide :class:`LLMProviderSettings`, cached after first load."""
    return LLMProviderSettings()


@settings_cache
def llm_store_connection_options() -> LlmStoreConnectionOptions:
    """Return the process-wide :class:`LlmStoreConnectionOptions`, cached after first load."""
    return LlmStoreConnectionOptions()


@settings_cache
def llm_checkpoint_connection_options() -> LlmCheckpointConnectionOptions:
    """Return the process-wide :class:`LlmCheckpointConnectionOptions`, cached after first load."""
    return LlmCheckpointConnectionOptions()


@settings_cache
def llm_settings() -> LLMSettings:
    """Return the process-wide :class:`LLMSettings`, cached after first load."""
    return LLMSettings()


@settings_cache
def embedding_settings() -> EmbeddingSettings:
    """Return the process-wide :class:`EmbeddingSettings`, cached after first load."""
    return EmbeddingSettings()


@settings_cache
def classifier_settings() -> ClassifierSettings:
    """Return the process-wide :class:`ClassifierSettings`, cached after first load."""
    return ClassifierSettings()


@settings_cache
def model_replay_settings() -> ModelReplaySettings:
    """Return the process-wide :class:`ModelReplaySettings`, cached after first load."""
    return ModelReplaySettings()
