"""A neutral settings group holding one templated-text field, registered for one test.

The registry is a copy for the test, so the group leaves with it.
"""

from __future__ import annotations

import pytest
from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.template import TemplatedText
from tai42_kit.settings import TaiBaseSettings
from tai42_kit.settings import registry as settings_registry

PROMPT_ENV = "PROMPTED_PROMPT"
OTHER_PROMPT_ENV = "PROMPTED_OTHER_PROMPT"
PARENT_ENV = "PROMPTEDPARENT_CHILD"


def register_prompted_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register ``PromptedSettings`` (two templated-text fields) and ``PromptedParent``, which nests it."""
    monkeypatch.setattr(settings_registry, "_REGISTRY", dict(settings_registry._REGISTRY))

    class PromptedSettings(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROMPTED_")

        prompt: TemplatedText | None = None
        other_prompt: TemplatedText | None = None
        note: str = "n"

    class PromptedParent(TaiBaseSettings):
        model_config = SettingsConfigDict(env_prefix="PROMPTEDPARENT_")

        child: PromptedSettings = Field(default_factory=PromptedSettings)


__all__ = ["OTHER_PROMPT_ENV", "PARENT_ENV", "PROMPT_ENV", "register_prompted_settings"]
