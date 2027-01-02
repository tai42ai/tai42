"""The @settings_cache accessor functions build their settings objects and are
registered for the global reset. Calling each with defaults exercises its body;
reset_all_settings afterward keeps the cached singletons from leaking.
"""

import pytest
from pydantic import ValidationError

from tai42_kit.clients.settings import ClientSettings, MCPClientSettings, mcp_client_settings
from tai42_kit.llm import settings as llm_settings_mod
from tai42_kit.logging.settings import LoggingSettings, logging_settings
from tai42_kit.settings.cache_registry import reset_all_settings
from tai42_kit.utils.data.jq_util import JqSettings, jq_settings


@pytest.fixture(autouse=True)
def _reset_after():
    yield
    reset_all_settings()


def test_client_settings_base_kwargs_not_implemented():
    with pytest.raises(NotImplementedError):
        ClientSettings().client_kwargs()


def test_logging_settings_accessor_builds():
    assert isinstance(logging_settings(), LoggingSettings)


def test_the_call_timeout_says_which_tool_calls_it_limits():
    description = MCPClientSettings.model_fields["call_timeout_seconds"].description
    assert description is not None
    assert "made through the kit's LangChain helper" in description
    assert "limits no other tool call" in description


def test_mcp_client_settings_accessor_builds_defaults():
    s = mcp_client_settings()
    assert isinstance(s, MCPClientSettings)
    assert s.connect_timeout_seconds == 30
    assert s.call_timeout_seconds == 300


def test_jq_settings_accessor_builds_defaults():
    s = jq_settings()
    assert isinstance(s, JqSettings)
    assert s.timeout_seconds == 10


def test_llm_settings_accessors_build():
    # Each cached accessor constructs its settings object from defaults.
    assert llm_settings_mod.trimming_middleware_settings().strategy == "last"
    assert llm_settings_mod.context_overflow_settings().methods == ["trimming"]
    assert llm_settings_mod.summarization_middleware_settings().keep_messages == 20
    assert llm_settings_mod.context_editing_settings().keep_tool_results == 3
    assert llm_settings_mod.llm_provider_settings().llm == "openai"
    assert llm_settings_mod.llm_settings().model == "gpt-4o"
    assert llm_settings_mod.embedding_settings().model == "text-embedding-3-small"
    assert isinstance(
        llm_settings_mod.llm_checkpoint_connection_options(), llm_settings_mod.LlmCheckpointConnectionOptions
    )


def test_unset_temperature_absent_from_provider_kwargs():
    # model_dump(exclude_none) feeds get_llm; an unset sampling param must not
    # reach the provider, so its key is absent entirely (no injected default).
    dumped = llm_settings_mod.LLMSettings().model_dump(exclude_none=True)
    assert "temperature" not in dumped


def test_configured_temperature_passes_through_unchanged():
    dumped = llm_settings_mod.LLMSettings(temperature=0.7).model_dump(exclude_none=True)
    assert dumped["temperature"] == 0.7


def test_checkpoint_retention_defaults():
    # Seven days for a thread its owner may still continue, one day after its owner marks it finished;
    # large checkpoint values are compressed above 64 KiB, and sub-values above 64 KiB are stored once per thread.
    provider = llm_settings_mod.LLMProviderSettings()
    assert provider.checkpoint_retention_waiting_minutes == 10080
    assert provider.checkpoint_retention_finished_minutes == 1440
    assert provider.checkpoint_inline_compress_bytes == 65536
    assert provider.checkpoint_shared_value_bytes == 65536


def test_checkpoint_inline_compress_bytes_none_turns_compression_off():
    assert (
        llm_settings_mod.LLMProviderSettings(checkpoint_inline_compress_bytes=None).checkpoint_inline_compress_bytes
        is None
    )


def test_checkpoint_shared_values_is_unset_by_default():
    assert llm_settings_mod.LLMProviderSettings().checkpoint_shared_values is None


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False), ("null", None), ("", None)])
def test_checkpoint_shared_values_from_the_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUES", raw)
    assert llm_settings_mod.LLMProviderSettings().checkpoint_shared_values is expected


def test_checkpoint_shared_value_bytes_null_from_the_environment_is_refused(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_SHARED_VALUE_BYTES", "null")
    with pytest.raises(ValidationError, match="checkpoint_shared_value_bytes"):
        llm_settings_mod.LLMProviderSettings()


def test_checkpoint_shared_value_bytes_none_is_refused():
    with pytest.raises(ValidationError, match="checkpoint_shared_value_bytes"):
        llm_settings_mod.LLMProviderSettings(checkpoint_shared_value_bytes=None)  # pyright: ignore[reportArgumentType] - the refused null is the input


def test_conn_string_defaults_to_none():
    # No hidden localhost: an unset conn string falls back per provider to the
    # shared connection namespace at the resource factory, not here.
    assert llm_settings_mod.LLMProviderSettings().checkpoint_conn_string is None


@pytest.mark.parametrize(
    "field",
    [
        "checkpoint_retention_waiting_minutes",
        "checkpoint_retention_finished_minutes",
        "checkpoint_inline_compress_bytes",
        "checkpoint_shared_value_bytes",
    ],
)
@pytest.mark.parametrize("bad", [0, -1, -60])
def test_checkpoint_retention_values_reject_non_positive(field, bad):
    with pytest.raises(ValidationError, match="greater than 0"):
        llm_settings_mod.LLMProviderSettings(**{field: bad})


def test_finished_retention_may_equal_waiting():
    s = llm_settings_mod.LLMProviderSettings(
        checkpoint_retention_waiting_minutes=60, checkpoint_retention_finished_minutes=60
    )
    assert s.checkpoint_retention_finished_minutes == 60


def test_finished_retention_longer_than_waiting_is_refused():
    with pytest.raises(ValidationError) as excinfo:
        llm_settings_mod.LLMProviderSettings(
            checkpoint_retention_waiting_minutes=60, checkpoint_retention_finished_minutes=61
        )
    assert (
        "LLM_PROVIDER_CHECKPOINT_RETENTION_FINISHED_MINUTES (61) must not exceed "
        "LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES (60): a finished thread is never kept longer than a "
        "waiting one"
    ) in str(excinfo.value)
