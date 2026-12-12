"""The deployment defaults an agent template takes where it names none of its own."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.sessions import TemplateTools, tools_entry_refusal

from tai42_kit.settings import TaiBaseSettings, settings_cache


def _check_tools(value: TemplateTools) -> TemplateTools:
    for entry in value if isinstance(value, list) else []:
        refusal = tools_entry_refusal(entry)
        if refusal is not None:
            raise ValueError(refusal)
    return value


class AgentTemplateDefaultsSettings(TaiBaseSettings):
    """The ``TAI_AGENTS_`` defaults of a template. Hot: every reader reads them at its use."""

    model_config = SettingsConfigDict(env_prefix="TAI_AGENTS_")

    default_tools: Annotated[TemplateTools, AfterValidator(_check_tools)] = Field(
        default_factory=list,
        description=(
            "The tools a template that names none may call: tool names, trailing-* patterns, or all-readable. "
            "Empty reaches no tool."
        ),
    )


@settings_cache
def agent_template_defaults() -> AgentTemplateDefaultsSettings:
    """The cached template defaults, rebuilt after every settings reset."""
    return AgentTemplateDefaultsSettings()


__all__ = ["AgentTemplateDefaultsSettings", "agent_template_defaults"]
