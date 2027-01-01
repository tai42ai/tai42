"""LLM + context-middleware settings, co-located with the llm impl.

``api_key`` is a ``SecretStr``, so it stays masked in repr/logs/tracebacks. It is
consumed as one ``model_dump -> **kwargs -> get_llm/get_embedding`` bundle; those
builders unwrap any ``SecretStr`` kwarg at their seam, so the plaintext is
revealed from the unwrap onward (the JSON cache key and provider construction) —
masked everywhere upstream of that seam. The LangGraph ``checkpoint_conn_string``
stays an opaque connection URL (an address, not a discrete secret); it defaults to
``None`` and is resolved per provider at the checkpoint call site, falling back to
the shared connection settings when left unset. A set conn string takes its identity
from the string alone and its connection behaviour (retry, timeouts) from its own
namespace: :class:`LlmCheckpointConnectionOptions`.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic.config import JsonDict
from pydantic_settings import SettingsConfigDict
from tai42_contract.template import TemplatedText

from tai42_kit.clients.settings import PostgresConnectionOptions, RedisConnectionOptions
from tai42_kit.settings import OwnRules, TaiBaseSettings, own_model_of, own_over, settings_cache

#: The longest time one request to a model may take in total, in whole seconds.
TotalTimeout = Annotated[int, Field(gt=0)]

ContextOverflowMethod = Literal["trimming", "summarization", "context_editing"]

# The mark of a field a model call may set its own value for.
_OWN_OF_A_MODEL_CALL: JsonDict = {"own_of": "model call"}


def _start_on_with_the_last_strategy(settings: "TrimmingMiddlewareSettings") -> "TrimmingMiddlewareSettings":
    """``settings``; raises where a start constraint is set with the strategy first."""
    if settings.start_on and settings.strategy == "first":
        raise ValueError("TRIMMING_MIDDLEWARE_START_ON needs TRIMMING_MIDDLEWARE_STRATEGY=last")
    return settings


def _composable_methods(methods: list[ContextOverflowMethod]) -> list[ContextOverflowMethod]:
    """``methods`` without duplicates, in order; raises where trimming stands with another method.

    An empty list is allowed and means no context management.
    """
    deduped = list(dict.fromkeys(methods))
    # Trimming deletes whole messages, discarding the history the other strategies need.
    if "trimming" in deduped and len(deduped) > 1:
        raise ValueError(
            "'trimming' cannot be composed with other methods: it drops whole "
            "messages, discarding the history the other strategies operate on"
        )
    return deduped


def _with_composable_methods(settings: "ContextOverflowSettings") -> "ContextOverflowSettings":
    """``settings`` with its methods as :func:`_composable_methods` accepts them."""
    return settings.model_copy(update={"methods": _composable_methods(settings.methods)})


class TrimmingMiddlewareSettings(TaiBaseSettings):
    """Behavior of the trimming context-overflow strategy.

    ``max_tokens`` bounds the history sent to the model. The caller's per-run
    system prompt is graph configuration (never message state): with
    ``include_system=True`` its tokens count against ``max_tokens`` — the history
    is trimmed to the budget minus the prompt — while ``include_system=False``
    scopes the budget to the history alone.
    """

    model_config = SettingsConfigDict(env_prefix="TRIMMING_MIDDLEWARE_")
    own_rules: ClassVar[OwnRules] = (_start_on_with_the_last_strategy,)

    strategy: Literal["first", "last"] = Field(
        default="last",
        description=(
            "Which messages trimming keeps: the most recent (last), or the earliest (first) and the current turn, "
            "which is the newest human message and all after it."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    max_tokens: int = Field(
        default=10_000,
        description="Token budget of the history sent to the model; the strategy says which messages beyond it go.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    include_system: bool = Field(
        default=True,
        description=(
            "Whether the caller's system prompt counts against the token budget; false budgets the history alone."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    allow_partial: bool = Field(
        default=False,
        description=(
            "Whether a message may be cut part-way to fit the budget; false keeps or drops whole messages. "
            "A message is never cut to none of its text."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    end_on: str | Sequence[str] | None = Field(
        default=None,
        description=(
            'Message type or types the kept history must end on, for example "human"; empty sets no constraint. '
            "A current turn that holds a tool result is never cut by it."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    start_on: str | Sequence[str] | None = Field(
        default=None,
        description=(
            'Message type or types the kept history must start on, for example "human"; empty sets no constraint. '
            "Only with the strategy last."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )

    @model_validator(mode="after")
    def _start_on_needs_the_last_strategy(self) -> Self:
        _start_on_with_the_last_strategy(self)
        return self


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
    own_rules: ClassVar[OwnRules] = (_with_composable_methods,)

    methods: list[ContextOverflowMethod] = Field(
        default=["trimming"],
        description=(
            "How a conversation past its limit is reduced, as a JSON list of trimming, summarization and "
            "context_editing; trimming cannot be combined with the others. An empty list turns it off."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )

    @field_validator("methods")
    @classmethod
    def _normalize_methods(cls, value: list[ContextOverflowMethod]) -> list[ContextOverflowMethod]:
        return _composable_methods(value)


class SummarizationMiddlewareSettings(TaiBaseSettings):
    """Behavior of the summarization context-overflow strategy."""

    model_config = SettingsConfigDict(env_prefix="SUMMARIZATION_MIDDLEWARE_")

    trigger_tokens: int = Field(
        default=5000,
        gt=0,
        description="History size, in tokens, at which older messages are summarized.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    keep_messages: int = Field(
        default=20,
        gt=0,
        description="Most recent messages kept word for word, never summarized.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    trim_tokens_to_summarize: int = Field(
        default=4000,
        description="Most tokens of history fed into one summary call.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    summary_prompt: TemplatedText | None = Field(
        default=None,
        description=(
            "Prompt used to write the summary, as a templated text (inline content or a stored template id, "
            "plus render values); empty uses the built-in prompt."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    model: str | None = Field(
        default=None,
        description=(
            "Name of the chat model that writes the summary, served by the chat's provider over the chat's own "
            "connection; empty uses the chat's model."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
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
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    keep_tool_results: int = Field(
        default=3,
        description="Most recent tool results never cleared.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    clear_at_least: int = Field(
        default=0,
        description="Fewest tokens one clearing pass reclaims; 0 sets no minimum.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    clear_tool_inputs: bool = Field(
        default=False,
        description="Whether the arguments of a cleared tool call are cleared too.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    exclude_tools: Sequence[str] = Field(
        default=(),
        description="Names of tools whose results are never cleared.",
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )


class TrimmingOwn(own_model_of(TrimmingMiddlewareSettings)):
    """How this call trims a long conversation; each value left unset is the installation's."""


class SummarizationOwn(own_model_of(SummarizationMiddlewareSettings)):
    """How this call summarizes a long conversation; each value left unset is the installation's."""


class ContextEditingOwn(own_model_of(ContextEditingSettings)):
    """How this call clears old tool results; each value left unset is the installation's."""


class ContextOverflowMethodsOwn(own_model_of(ContextOverflowSettings)):
    """Which methods shorten this call's conversation; left unset they are the installation's."""


class ContextOverflowOwn(ContextOverflowMethodsOwn):
    """How this call shortens a long conversation; each value left unset is the installation's."""

    trimming: TrimmingOwn | None = Field(default=None, title="Trimming")
    summarization: SummarizationOwn | None = Field(default=None, title="Summarization")
    context_editing: ContextEditingOwn | None = Field(default=None, title="Context Editing")


@dataclass(frozen=True)
class ContextOverflowEffective:
    """The context-overflow settings one loop runs with, its caller's own laid over the installation's."""

    context_overflow: ContextOverflowSettings
    trimming: TrimmingMiddlewareSettings
    summarization: SummarizationMiddlewareSettings
    context_editing: ContextEditingSettings

    @classmethod
    def installation(cls) -> Self:
        """The installation's settings."""
        return cls(
            context_overflow=context_overflow_settings(),
            trimming=trimming_middleware_settings(),
            summarization=summarization_middleware_settings(),
            context_editing=context_editing_settings(),
        )

    @classmethod
    def of(cls, own: ContextOverflowOwn | None) -> Self:
        """The installation's settings with the values ``own`` sets laid over them.

        Raises ``ValueError``, in the words the installation's settings are refused with, where the
        values together break a group's rule.
        """
        installation = cls.installation()
        if own is None:
            return installation
        # The methods alone: laid over whole, the other groups would enter the methods' settings.
        methods = ContextOverflowMethodsOwn.model_validate(own.model_dump(include={"methods"}))
        return cls(
            context_overflow=own_over(installation.context_overflow, methods),
            trimming=own_over(installation.trimming, own.trimming),
            summarization=own_over(installation.summarization, own.summarization),
            context_editing=own_over(installation.context_editing, own.context_editing),
        )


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
            "Seconds one try of an embedding request may wait for the provider's answer: for the whole of it or for "
            "each next piece, as the provider's client counts; empty uses the provider's default. "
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
            "Extra model parameters as a JSON object: call parameters for OpenAI, loader parameters for HuggingFace. "
            "A HuggingFace model runs on the server; the download of ready-made compiled code from Hugging Face "
            "for it stays off unless the server's environment sets USE_HUB_KERNELS=YES. Some models fetch their "
            "own on a GPU all the same, such as the types yoso, mra and rwkv."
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
        description=(
            "Seconds one try of a classifier request may wait for the provider's answer: for the whole of it or for "
            "each next piece, as the provider's client counts; empty uses the provider's default."
        ),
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
        description=(
            "Seconds one try of a model request may wait for the provider's answer: for the whole of it or for each "
            "next piece, as the provider's client counts; empty uses the provider's default."
        ),
    )
    total_timeout: TotalTimeout | None = Field(
        default=None,
        description=(
            "Longest time, in seconds, one model request may take in total: from its start until its answer is "
            "finished, the pieces of a streamed answer and the retries inside the request included. A request past it "
            "fails. Empty sets no such limit."
        ),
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
        description="API version of the chat provider; used by Google only, refused by the others.",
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
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    system_prompt_cache_default: bool = Field(
        default=True,
        description=(
            "Whether a system prompt the caller gives no cache mark gets the provider's default cache mark; "
            "a provider that takes no mark gets none."
        ),
    )


class LLMProviderSettings(TaiBaseSettings):
    """Selects the LLM, embedding, classifier, and checkpoint provider implementations and the checkpoint connection."""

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
    classifier: str = Field(default="typesafe", description="Classifier model provider: typesafe, openai or google.")
    checkpoint: str = Field(
        default="redis",
        description="Store that keeps agent checkpoints (conversation state): redis, postgres, sqlite or memory.",
    )
    checkpoint_conn_string: str | None = Field(
        default=None,
        description=(
            "Connection string of the checkpoint store; empty uses the store's default connection settings, "
            "which sqlite has none of: it needs a connection string."
        ),
    )
    checkpoint_retention_waiting_minutes: int = Field(
        default=10080,
        gt=0,
        description=(
            "Minutes a checkpoint thread that may still continue (a parked run, an open conversation) is kept "
            "after its last write; longer where its run waits for longer."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
    )
    checkpoint_retention_finished_minutes: int = Field(
        default=1440,
        gt=0,
        description=(
            "Minutes a checkpoint thread marked finished is kept before it is deleted; "
            "must not exceed the waiting retention. Only the deployment's own checkpoint store is swept."
        ),
        json_schema_extra=_OWN_OF_A_MODEL_CALL,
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


# Written out: the settings' own names carry the store's prefix. The ceiling is held where the two are resolved.
class ThreadRetentionOwn(BaseModel):
    """How long this call's thread is kept, never longer than the installation's.

    An unset ``waiting_minutes`` is the installation's; an unset ``finished_minutes`` is the installation's, but never
    longer than this call's own waiting.
    """

    model_config = ConfigDict(extra="forbid")

    waiting_minutes: int | None = Field(
        default=None, gt=0, description="Minutes the thread is kept after its last write."
    )
    finished_minutes: int | None = Field(
        default=None,
        gt=0,
        description="Minutes the thread is kept once its run has ended, where the call named no thread.",
    )


class LlmCheckpointConnectionOptions(RedisConnectionOptions, PostgresConnectionOptions):
    """Connection behaviour of the checkpointer opened on ``LLM_PROVIDER_CHECKPOINT_CONN_STRING``.

    Read only when that conn string is set: the string is the checkpointer's whole identity,
    and these options are its retry and timeouts (the Redis ones for a Redis string,
    ``pg_retry_attempts`` for a Postgres one). With the conn string unset the checkpointer
    uses the base connection namespace, these options included.
    """

    model_config = SettingsConfigDict(env_prefix="LLM_PROVIDER_CHECKPOINT_")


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
