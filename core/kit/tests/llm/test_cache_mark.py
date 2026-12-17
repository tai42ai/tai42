"""``system_prompt_content_kwargs``: the caller's mark where given, else the provider's default on a system prompt."""

import pytest

from tai42_kit.llm.cache_mark import system_prompt_content_kwargs
from tai42_kit.llm.runtime import build_system_message

_ANTHROPIC_MARK = {"cache_control": {"type": "ephemeral"}}


def test_a_system_prompt_takes_the_providers_default_mark() -> None:
    kwargs = system_prompt_content_kwargs("anthropic", "rules", None)
    assert kwargs == _ANTHROPIC_MARK
    message = build_system_message("rules", kwargs)
    assert message is not None
    assert message.content == [{"type": "text", "text": "rules", **_ANTHROPIC_MARK}]


def test_a_provider_that_takes_no_mark_gets_none() -> None:
    assert system_prompt_content_kwargs("openai", "rules", None) is None


def test_the_default_is_off_under_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_LOOP_SYSTEM_PROMPT_CACHE_DEFAULT", "false")
    assert system_prompt_content_kwargs("anthropic", "rules", None) is None


@pytest.mark.parametrize("system_prompt", ["", None])
def test_an_empty_system_prompt_takes_no_mark(system_prompt: str | None) -> None:
    kwargs = system_prompt_content_kwargs("anthropic", system_prompt, None)
    assert kwargs is None
    assert build_system_message(system_prompt, kwargs) is None


def test_the_callers_mark_stands_in_the_defaults_place() -> None:
    own = {"cache_control": {"type": "ephemeral", "ttl": "1h"}}
    assert system_prompt_content_kwargs("anthropic", "rules", own) is own


def test_the_callers_empty_mark_stands_and_marks_nothing() -> None:
    kwargs = system_prompt_content_kwargs("anthropic", "rules", {})
    assert kwargs == {}
    message = build_system_message("rules", kwargs)
    assert message is not None
    assert message.content == "rules"


def test_the_default_for_an_unknown_provider_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported chat model provider: 'nope'"):
        system_prompt_content_kwargs("nope", "rules", None)
