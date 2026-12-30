import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.template import TemplatedText

from tai42_kit.llm.settings import (
    ContextOverflowEffective,
    ContextOverflowOwn,
    ContextOverflowSettings,
    SummarizationMiddlewareSettings,
    ThreadRetentionOwn,
    TrimmingMiddlewareSettings,
    context_editing_settings,
    context_overflow_settings,
    summarization_middleware_settings,
    trimming_middleware_settings,
)
from tai42_kit.settings import TaiBaseSettings, own_model_of, own_over, reset_all_settings

from ..registered_groups import registered_group  # noqa: TID252 shared across the suite's packages


class TestContextOverflowMethodsValidator:
    def test_default_is_trimming(self):
        assert ContextOverflowSettings().methods == ["trimming"]

    def test_single_method_accepted(self):
        assert ContextOverflowSettings(methods=["summarization"]).methods == ["summarization"]

    def test_summarization_and_context_editing_compose(self):
        settings = ContextOverflowSettings(methods=["context_editing", "summarization"])
        assert settings.methods == ["context_editing", "summarization"]

    def test_empty_methods_allowed(self):
        # Explicitly empty = no context management; normalized, not rejected.
        assert ContextOverflowSettings(methods=[]).methods == []

    def test_duplicate_methods_deduped(self):
        settings = ContextOverflowSettings(methods=["context_editing", "summarization", "context_editing"])
        assert settings.methods == ["context_editing", "summarization"]

    def test_duplicate_trimming_deduped_to_single(self):
        # ["trimming","trimming"] dedupes to ["trimming"] -> valid, no conflict.
        assert ContextOverflowSettings(methods=["trimming", "trimming"]).methods == ["trimming"]

    def test_trimming_cannot_compose_with_others(self):
        with pytest.raises(ValidationError, match="cannot be composed"):
            ContextOverflowSettings(methods=["trimming", "summarization"])

    def test_unknown_method_rejected(self):
        with pytest.raises(ValidationError):
            ContextOverflowSettings(methods=["bogus"])  # type: ignore[list-item]  # intentionally invalid


def _own_over[S: TaiBaseSettings](installation: S, **own: Any) -> S:
    return own_over(installation, own_model_of(type(installation)).model_validate(own))


class TestOwnValues:
    def test_own_methods_win_and_are_deduped(self):
        settings = _own_over(ContextOverflowSettings(), methods=["summarization", "summarization"])
        assert settings.methods == ["summarization"]

    def test_own_empty_methods_turn_it_off(self):
        assert _own_over(ContextOverflowSettings(), methods=[]).methods == []

    def test_own_methods_are_refused_with_the_installations_message(self):
        with pytest.raises(ValidationError) as refused:
            ContextOverflowSettings(methods=["trimming", "summarization"])
        message = str(refused.value.errors()[0].get("ctx", {})["error"])
        with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
            _own_over(ContextOverflowSettings(), methods=["trimming", "summarization"])

    @pytest.mark.parametrize(
        ("installation", "own"),
        [
            ({}, {"strategy": "first", "start_on": "human"}),
            ({"strategy": "first"}, {"start_on": "human"}),
            ({"start_on": "human"}, {"strategy": "first"}),
        ],
    )
    def test_own_start_on_is_refused_with_the_installations_message(
        self, installation: dict[str, Any], own: dict[str, Any]
    ):
        with pytest.raises(ValueError, match=r"^TRIMMING_MIDDLEWARE_START_ON needs TRIMMING_MIDDLEWARE_STRATEGY=last$"):
            _own_over(TrimmingMiddlewareSettings(**installation), **own)

    def test_an_own_summary_prompt_stays_a_templated_text(self):
        settings = _own_over(SummarizationMiddlewareSettings(), summary_prompt={"content": "Sum it up."})
        assert isinstance(settings.summary_prompt, TemplatedText)
        assert settings.summary_prompt.content == "Sum it up."


@pytest.fixture
def installation(monkeypatch: pytest.MonkeyPatch) -> Iterator[ContextOverflowEffective]:
    """An installation that sets a value of its own in every group."""
    for name, value in {
        "CONTEXT_OVERFLOW_METHODS": '["context_editing"]',
        "TRIMMING_MIDDLEWARE_START_ON": "human",
        "TRIMMING_MIDDLEWARE_MAX_TOKENS": "111",
        "SUMMARIZATION_MIDDLEWARE_KEEP_MESSAGES": "222",
        "CONTEXT_EDITING_TRIGGER_TOKENS": "333",
    }.items():
        monkeypatch.setenv(name, value)
    reset_all_settings()
    yield ContextOverflowEffective.installation()
    monkeypatch.undo()
    reset_all_settings()


class TestContextOverflowEffective:
    def test_the_installations_are_its_four_groups(self, installation: ContextOverflowEffective):
        assert installation.context_overflow == context_overflow_settings()
        assert installation.trimming == trimming_middleware_settings()
        assert installation.summarization == summarization_middleware_settings()
        assert installation.context_editing == context_editing_settings()
        assert installation.trimming.max_tokens == 111

    @pytest.mark.parametrize("own", [None, {}, {"methods": None, "trimming": {}, "summarization": None}])
    def test_with_nothing_set_it_is_the_installations(
        self, installation: ContextOverflowEffective, own: dict[str, Any] | None
    ):
        declared = None if own is None else ContextOverflowOwn.model_validate(own)
        assert ContextOverflowEffective.of(declared) == installation

    def test_a_set_value_wins_in_its_group_and_every_other_stays(self, installation: ContextOverflowEffective):
        own = ContextOverflowOwn.model_validate(
            {
                "methods": ["summarization"],
                "trimming": {"max_tokens": 1},
                "summarization": {"trigger_tokens": 2},
                "context_editing": {"exclude_tools": ["kept"]},
            }
        )
        assert ContextOverflowEffective.of(own) == ContextOverflowEffective(
            context_overflow=installation.context_overflow.model_copy(update={"methods": ["summarization"]}),
            trimming=installation.trimming.model_copy(update={"max_tokens": 1}),
            summarization=installation.summarization.model_copy(update={"trigger_tokens": 2}),
            context_editing=installation.context_editing.model_copy(update={"exclude_tools": ["kept"]}),
        )

    @pytest.mark.parametrize(
        ("group", "field", "value"),
        [
            ("trimming", "include_system", False),
            ("trimming", "allow_partial", True),
            ("trimming", "end_on", "human"),
            ("summarization", "trim_tokens_to_summarize", 3),
            ("context_editing", "trigger_tokens", 4),
            ("context_editing", "keep_tool_results", 5),
            ("context_editing", "clear_at_least", 6),
            ("context_editing", "clear_tool_inputs", True),
        ],
    )
    def test_each_value_of_a_group_wins_alone(
        self, installation: ContextOverflowEffective, group: str, field: str, value: object
    ):
        installed = getattr(installation, group)
        assert getattr(installed, field) != value
        own = ContextOverflowOwn.model_validate({group: {field: value}})
        assert ContextOverflowEffective.of(own) == replace(
            installation, **{group: installed.model_copy(update={field: value})}
        )

    def test_a_group_set_beside_no_methods_keeps_the_installations_methods(
        self, installation: ContextOverflowEffective
    ):
        own = ContextOverflowOwn.model_validate({"trimming": {"max_tokens": 1}})
        assert ContextOverflowEffective.of(own).context_overflow == installation.context_overflow

    def test_the_summary_prompt_stays_a_templated_text(self):
        own = ContextOverflowOwn.model_validate({"summarization": {"summary_prompt": {"content": "Sum it up."}}})
        assert ContextOverflowEffective.of(own).summarization.summary_prompt == TemplatedText(content="Sum it up.")

    @pytest.mark.usefixtures("installation")
    @pytest.mark.parametrize(
        ("own", "refusal"),
        [
            ({"methods": ["trimming", "summarization"]}, "^'trimming' cannot be composed with other methods"),
            (
                {"trimming": {"strategy": "first"}},
                "^TRIMMING_MIDDLEWARE_START_ON needs TRIMMING_MIDDLEWARE_STRATEGY=last$",
            ),
        ],
        ids=["methods", "start_on"],
    )
    def test_values_that_break_a_groups_rule_are_refused(self, own: dict[str, Any], refusal: str):
        with pytest.raises(ValueError, match=refusal):
            ContextOverflowEffective.of(ContextOverflowOwn.model_validate(own))

    @pytest.mark.parametrize("own", [{"limit": 1}, {"trimming": {"limit": 1}}])
    def test_an_unknown_key_is_refused(self, own: dict[str, Any]):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            ContextOverflowOwn.model_validate(own)

    @pytest.mark.parametrize("field", ["trigger_tokens", "keep_messages"])
    @pytest.mark.parametrize("value", [0, -1])
    def test_a_summarization_number_below_one_is_refused_by_its_name(self, field: str, value: int):
        with pytest.raises(ValidationError, match=rf"summarization\.{field}\n.*should be greater than 0"):
            ContextOverflowOwn.model_validate({"summarization": {field: value}})
        with pytest.raises(ValidationError, match=rf"{field}\n.*should be greater than 0"):
            SummarizationMiddlewareSettings.model_validate({field: value})

    def test_it_reads_back_from_its_json(self):
        own = ContextOverflowOwn.model_validate(
            {
                "methods": ["summarization"],
                "trimming": {"end_on": ["human", "tool"]},
                "summarization": {"summary_prompt": {"id": "stored"}},
            }
        )
        assert ContextOverflowOwn.model_validate_json(own.model_dump_json()) == own


class TestThreadRetentionOwn:
    def test_each_value_stands_alone(self):
        assert ThreadRetentionOwn(waiting_minutes=5).model_dump(exclude_none=True) == {"waiting_minutes": 5}
        assert ThreadRetentionOwn(finished_minutes=5).model_dump(exclude_none=True) == {"finished_minutes": 5}

    @pytest.mark.parametrize("own", [{"waiting_minutes": 0}, {"finished_minutes": 0}, {"minutes": 1}])
    def test_zero_and_an_unknown_key_are_refused(self, own: dict[str, int]):
        with pytest.raises(ValidationError):
            ThreadRetentionOwn.model_validate(own)


def test_the_settings_a_model_call_may_own_are_marked():
    marked = {
        group: [field.name for field in registered_group(group).fields if field.own_of == "model call"]
        for group in (
            "ContextOverflowSettings",
            "TrimmingMiddlewareSettings",
            "SummarizationMiddlewareSettings",
            "ContextEditingSettings",
            "LLMLoopSettings",
            "LLMProviderSettings",
        )
    }
    assert marked == {
        "ContextOverflowSettings": ["methods"],
        "TrimmingMiddlewareSettings": [
            "strategy",
            "max_tokens",
            "include_system",
            "allow_partial",
            "end_on",
            "start_on",
        ],
        "SummarizationMiddlewareSettings": [
            "trigger_tokens",
            "keep_messages",
            "trim_tokens_to_summarize",
            "summary_prompt",
            "model",
        ],
        "ContextEditingSettings": [
            "trigger_tokens",
            "keep_tool_results",
            "clear_at_least",
            "clear_tool_inputs",
            "exclude_tools",
        ],
        "LLMLoopSettings": ["structured_output_retries"],
        "LLMProviderSettings": ["checkpoint_retention_waiting_minutes", "checkpoint_retention_finished_minutes"],
    }
