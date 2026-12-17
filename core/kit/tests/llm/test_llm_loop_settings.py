"""``LLMLoopSettings`` reads the ``LLM_LOOP_`` namespace: the rail's re-prompts and the default cache mark."""

import pytest
from pydantic import ValidationError

from tai42_kit.llm.settings import LLMLoopSettings, llm_loop_settings


def test_the_defaults_are_three_re_prompts_and_the_cache_mark_on() -> None:
    settings = llm_loop_settings()
    assert settings.structured_output_retries == 3
    assert settings.system_prompt_cache_default is True


def test_both_settings_are_read_from_the_loop_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_LOOP_STRUCTURED_OUTPUT_RETRIES", "0")
    monkeypatch.setenv("LLM_LOOP_SYSTEM_PROMPT_CACHE_DEFAULT", "false")
    settings = llm_loop_settings()
    assert settings.structured_output_retries == 0
    assert settings.system_prompt_cache_default is False


def test_a_negative_re_prompt_count_is_refused() -> None:
    with pytest.raises(ValidationError, match="structured_output_retries"):
        LLMLoopSettings(structured_output_retries=-1)
