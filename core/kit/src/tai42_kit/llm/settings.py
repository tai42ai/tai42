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

    ``max_tokens`` bounds the history sent to the model. The caller's per-run
    system prompt is graph configuration (never message state): with
    ``include_system=True`` its tokens count against ``max_tokens`` — the history
    is trimmed to the budget minus the prompt — while ``include_system=False``
    scopes the budget to the history alone. The list of tools on demand and the
    loaded tool definitions are never counted.
    """

    model_config = SettingsConfigDict(env_prefix="TRIMMING_MIDDLEWARE_")

    strategy: Literal["first", "last"] = Field(
        default="last",
        description="Which messages trimming keeps: the most recent (last) or the earliest (first).",
    )
    max_tokens: int = Field(
        default=5000,
        description="Token budget of the history sent to the model; older messages beyond it are dropped.",
    )
    include_system: bool = Field(
        default=True,
        description=(
            "Whether the caller's system prompt counts against the token budget; false budgets the history alone. "
            "The list of tools on demand and the loaded tool definitions never count."
        ),
    )
    allow_partial: bool = Field(
        default=False,
        description="Whether a message may be cut part-way to fit the budget; false keeps or drops whole messages.",
    )
    end_on: str | Sequence[str] | None = Field(
        default=None,
        description=(
            'Message type or types the kept history must end on, for example "human"; empty sets no constraint.'
        ),
    )
    start_on: str | Sequence[str] | None = Field(
        default=None,
        description=(
            'Message type or types the kept history must start on, for example "human"; empty sets no constraint.'
        ),
    )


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

    methods: list[ContextOverflowMethod] = Field(
        default=["trimming"],
        description=(
            "How a conversation past its limit is reduced, as a JSON list of trimming, summarization and "
            "context_editing; trimming cannot be combined with the others. An empty list turns it off."
        ),
    )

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

    trigger_tokens: int = Field(
        default=5000,
        description="History size, in tokens, at which older messages are summarized.",
    )
    keep_messages: int = Field(default=20, description="Most recent messages kept word for word, never summarized.")
    trim_tokens_to_summarize: int = Field(
        default=4000,
        description="Most tokens of history fed into one summary call.",
    )
    summary_prompt: TemplatedText | None = Field(
        default=None,
        description=(
            "Prompt used to write the summary, as a templated text (inline content or a stored template id, "
            "plus render values); empty uses the built-in prompt."
        ),
    )


class ContextEditingSettings(TaiBaseSettings):
    """Behavior of the context-editing strategy (clears stale tool outputs).

    Mirrors LangChain's ``ClearToolUsesEdit`` (Anthropic-style context editing):
    once the history crosses ``trigger_tokens`` the oldest tool results are
    replaced with a placeholder, preserving the ``keep_tool_results`` most
    recent ones.
    """

    model_config = SettingsConfigDict(env_prefix="CONTEXT_EDITING_")

    trigger_tokens: int = Field(
        default=100_000,
        description="History size, in tokens, at which the oldest tool results are replaced with a placeholder.",
    )
    keep_tool_results: int = Field(default=3, description="Most recent tool results never cleared.")
    clear_at_least: int = Field(default=0, description="Fewest tokens one clearing pass reclaims; 0 sets no minimum.")
    clear_tool_inputs: bool = Field(
        default=False,
        description="Whether the arguments of a cleared tool call are cleared too.",
    )
    exclude_tools: Sequence[str] = Field(default=(), description="Names of tools whose results are never cleared.")


class EmbeddingSettings(TaiBaseSettings):
    """Provider-agnostic embedding-model configuration read from the ``EMBEDDING_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="EMBEDDING_")

    # A setting the selected provider's embedding builder cannot carry is refused at build, naming it.
    model: str = Field(default="text-embedding-3-small", description="Name of the embedding model.")
    base_url: str | None = Field(
        default=None,
        description=(
            "API base URL of the embedding provider; empty uses the provider's own. "
            "Used by OpenAI, Mistral, Google and Ollama; refused by HuggingFace."
        ),
    )
    api_key: SecretStr | None = Field(
        default=None,
        description=(
            "API key of the embedding provider (a bearer header for Ollama, a hub token for HuggingFace); "
            "empty leaves it to the provider's own credential lookup."
        ),
    )
    api_version: str | None = Field(
        default=None,
        description="API version of the embedding provider; used by Google only, refused by the others.",
    )
    timeout: int | None = Field(
        default=None,
        description=(
            "Seconds one embedding request may take; empty uses the provider's default. "
            "Used by OpenAI, Mistral and Ollama; refused by Google and HuggingFace."
        ),
    )
    user_agent: str | None = Field(
        default=None,
        description="User-Agent header sent with embedding requests; used by OpenAI and Google, refused by the others.",
    )
    task: str | None = Field(
        default=None,
        description="Embedding task type; no current provider accepts it, so any value is refused.",
    )
    model_kwargs: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Extra model parameters as a JSON object: call parameters for OpenAI, loader parameters for HuggingFace."
        ),
    )


class ClassifierSettings(TaiBaseSettings):
    """Provider-agnostic classifier-model configuration read from the ``CLASSIFIER_`` env namespace.

    The four fields are the classifier provider constructor's arguments; they are
    consumed as one ``model_dump -> **kwargs -> get_classifier`` bundle. A ``None``
    is dropped before it reaches the provider (``with_fallbacks`` dumps
    ``exclude_none``), so an unset ``api_key`` falls through to the provider's own
    credential resolution and its loud error when none is available.
    """

    model_config = SettingsConfigDict(env_prefix="CLASSIFIER_")

    model: str = Field(default="jev-latest", description="Name of the classifier model.")
    base_url: str | None = Field(
        default=None,
        description="API base URL of the classifier provider; empty uses the provider's own.",
    )
    api_key: SecretStr | None = Field(
        default=None,
        description="API key of the classifier provider; empty leaves it to the provider's own credential lookup.",
    )
    timeout: int | None = Field(
        default=None,
        description="Seconds one classifier request may take; empty uses the provider's default.",
    )


class LLMSettings(TaiBaseSettings):
    """Provider-agnostic chat-model configuration read from the ``LLM_`` env namespace."""

    model_config = SettingsConfigDict(env_prefix="LLM_")
    # A setting the selected provider's chat builder cannot carry is refused at build, naming it.
    model: str = Field(default="gpt-4o", description="Name of the chat model.")
    temperature: float | None = Field(
        default=None,
        description="Sampling temperature sent to the model; empty uses the provider's default.",
    )
    max_tokens: int | None = Field(
        default=None,
        description="Most tokens the model may generate in one answer; empty uses the provider's default.",
    )
    timeout: int | None = Field(
        default=None,
        description="Seconds one model request may take; empty uses the provider's default.",
    )
    base_url: str | None = Field(
        default=None,
        description=(
            "API base URL of the chat provider (for HuggingFace, a served endpoint); empty uses the provider's own."
        ),
    )
    api_key: SecretStr | None = Field(
        default=None,
        description=(
            "API key of the chat provider (a bearer header for Ollama); "
            "empty leaves it to the provider's own credential lookup."
        ),
    )
    api_version: str | None = Field(
        default=None,
        description="API version of the chat provider; used by Google and Mistral, refused by the others.",
    )
    top_p: float | None = Field(
        default=None,
        description="Nucleus-sampling probability mass sent to the model; empty uses the provider's default.",
    )
    top_k: int | None = Field(
        default=None,
        description=(
            "Number of top tokens sampled from; empty uses the provider's default. "
            "Used by Anthropic, Mistral, Google and Ollama; refused by OpenAI, xAI and HuggingFace."
        ),
    )
    n: int | None = Field(
        default=None,
        description=(
            "Number of answers generated per request; empty uses the provider's default. "
            "Refused by Anthropic and Ollama."
        ),
    )
    reasoning_effort: str | None = Field(
        default=None,
        description=(
            "Reasoning effort level sent to the model, for example low, medium or high; a level the model does "
            "not support is refused. Empty uses the model's default."
        ),
    )


class LLMLoopSettings(TaiBaseSettings):
    """The model loop's structured-output re-prompts and its default system-prompt cache mark."""

    model_config = SettingsConfigDict(env_prefix="LLM_LOOP_")

    structured_output_retries: int = Field(
        default=3,
        ge=0,
        description=(
            "How many times the model is re-prompted after an answer that does not match the response format; "
            "past it the run fails."
        ),
    )
    system_prompt_cache_default: bool = Field(
        default=True,
        description=(
            "Whether a system prompt the caller gives no cache mark gets the provider's default cache mark; "
            "a provider that takes no mark gets none."
        ),
    )


class LLMProviderSettings(TaiBaseSettings):
    """Selects the LLM, embedding, checkpoint, and store provider implementations and their connection strings."""

    # ``null`` sets an optional value to ``None`` (an empty value means "unset" and keeps the default),
    # so a deployment can turn the inline checkpoint compression off or leave the shared values to the store.
    model_config = SettingsConfigDict(env_prefix="LLM_PROVIDER_", env_parse_none_str="null")
    env_prefix_owned: ClassVar[bool] = True

    llm: str = Field(
        default="openai",
        description="Chat model provider: openai, anthropic, google, mistral, xai, ollama or huggingface.",
    )
    embedding: str = Field(
        default="openai",
        description="Embedding model provider: openai, google, mistral, ollama or huggingface.",
    )
    classifier: str = Field(default="typesafe", description="Classifier model provider.")
    checkpoint: str = Field(
        default="redis",
        description="Store that keeps agent checkpoints (conversation state): redis, postgres, sqlite or memory.",
    )
    checkpoint_conn_string: str | None = Field(
        default=None,
        description=("Connection string of the checkpoint store; empty uses the store's default connection settings."),
    )
    checkpoint_retention_waiting_minutes: int = Field(
        default=10080,
        gt=0,
        description=(
            "Minutes a checkpoint thread that may still continue (a parked run, an open conversation) is kept "
            "after its last write."
        ),
    )
    checkpoint_retention_finished_minutes: int = Field(
        default=1440,
        gt=0,
        description=(
            "Minutes a checkpoint thread marked finished is kept before it is deleted; "
            "must not exceed the waiting retention."
        ),
    )
    checkpoint_inline_compress_bytes: int | None = Field(
        default=65536,
        gt=0,
        description="Checkpoint values larger than this many bytes are stored compressed; null turns compression off.",
    )
    checkpoint_shared_values: bool | None = Field(
        default=None,
        description="Store large checkpoint sub-values once per thread: unset, on for a store that copies "
        "channel values into every checkpoint and off for one that stores a channel once per version; "
        "`true`/`false` set it for every store this deployment opens.",
    )
    checkpoint_shared_value_bytes: int = Field(
        default=65536,
        gt=0,
        description="Where large values are stored once, a sub-value whose encoding is larger than this many "
        "bytes is stored once per thread and referenced.",
    )
    store: str = Field(
        default="redis", description="Store that keeps agent long-term memory: memory, sqlite, postgres or redis."
    )
    store_conn_string: str | None = Field(
        default=None,
        description="Connection string of the memory store; empty uses the store's default connection settings.",
    )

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
def llm_loop_settings() -> LLMLoopSettings:
    """Return the process-wide :class:`LLMLoopSettings`, cached after first load."""
    return LLMLoopSettings()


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
