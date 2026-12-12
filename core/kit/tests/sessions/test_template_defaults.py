"""``TAI_AGENTS_DEFAULT_TOOLS`` — the tools a template that names none may call."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tai42_kit.sessions import AgentTemplateDefaultsSettings, agent_template_defaults


def test_the_core_default_reaches_no_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_AGENTS_DEFAULT_TOOLS", raising=False)
    assert AgentTemplateDefaultsSettings().default_tools == []


def test_names_and_patterns_read_as_a_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["docs_*", "generate_uuid"]')
    assert AgentTemplateDefaultsSettings().default_tools == ["docs_*", "generate_uuid"]


@pytest.mark.parametrize("value", ["all-readable", '"all-readable"'])
def test_all_readable_reads_bare_or_quoted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", value)
    assert AgentTemplateDefaultsSettings().default_tools == "all-readable"


def test_a_star_inside_a_pattern_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["do*cs"]')
    with pytest.raises(ValidationError, match=r"invalid tools entry 'do\*cs': a tool name or a pattern ending in \*"):
        AgentTemplateDefaultsSettings()


def test_the_reader_is_cached_until_the_settings_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["docs_*"]')
    agent_template_defaults.cache_clear()
    first = agent_template_defaults()
    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["other_*"]')
    assert agent_template_defaults() is first
    agent_template_defaults.cache_clear()
    assert agent_template_defaults().default_tools == ["other_*"]
    agent_template_defaults.cache_clear()
