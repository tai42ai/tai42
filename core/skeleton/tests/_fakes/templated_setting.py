"""A neutral settings group holding one templated-text field, registered for one block."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.template import TemplatedText
from tai42_kit.settings import TaiBaseSettings
from tai42_kit.settings import registry as settings_registry

PROMPT_ENV = "PROMPTED_PROMPT"
OTHER_PROMPT_ENV = "PROMPTED_OTHER_PROMPT"
PARENT_ENV = "PROMPTEDPARENT_CHILD"


@contextmanager
def prompted_settings_registered() -> Iterator[None]:
    """Register ``PromptedSettings`` (two templated-text fields) and ``PromptedParent``, nesting it, for the block."""
    with settings_registry.registrations_kept():

        class PromptedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="PROMPTED_")

            prompt: TemplatedText | None = None
            other_prompt: TemplatedText | None = None
            note: str = "n"

        class PromptedParent(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="PROMPTEDPARENT_")

            child: PromptedSettings = Field(default_factory=PromptedSettings)

        yield


__all__ = ["OTHER_PROMPT_ENV", "PARENT_ENV", "PROMPT_ENV", "prompted_settings_registered"]
