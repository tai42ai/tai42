"""Neutral settings groups naming stored files: templated texts flat and nested, and a tool call, for one block."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any

from pydantic import BaseModel, Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.template import TemplatedText
from tai42_contract.tools import ToolKwargsOf
from tai42_kit.settings import TaiBaseSettings
from tai42_kit.settings import registry as settings_registry

PROMPT_ENV = "PROMPTED_PROMPT"
OTHER_PROMPT_ENV = "PROMPTED_OTHER_PROMPT"
PARENT_ENV = "PROMPTEDPARENT_CHILD"
SHAPE_ENV = "SHAPED_SHAPE"
HANDLER_ENV = "HANDLED_HANDLER"
NULLABLE_HANDLER_ENV = "HANDLED_NULLABLE_HANDLER"


class PromptPart(BaseModel):
    prompt: TemplatedText


class PromptShape(BaseModel):
    expr: TemplatedText | None = None
    label: str = "l"
    child: PromptPart | None = None


class HandlerShape(BaseModel):
    expr: TemplatedText | None = None
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any], ToolKwargsOf("tool")] = Field(default_factory=dict)


class NullableHandlerShape(BaseModel):
    tool: str | None = None
    tool_kwargs: Annotated[dict[str, Any] | None, ToolKwargsOf("tool")] = None


@contextmanager
def prompted_settings_registered() -> Iterator[None]:
    """Register ``PromptedSettings`` (two templated-text fields), ``PromptedParent`` nesting it, and ``ShapedSettings``.

    ``ShapedSettings.shape`` is a model holding a templated text, a plain field and a model holding another;
    ``HandledSettings.handler`` holds a templated text and the kwargs of a call of the tool its ``tool`` names,
    ``HandledSettings.nullable_handler`` such kwargs that may be ``null``.
    """
    with settings_registry.registrations_kept():

        class PromptedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="PROMPTED_")

            prompt: TemplatedText | None = None
            other_prompt: TemplatedText | None = None
            note: str = "n"

        class PromptedParent(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="PROMPTEDPARENT_")

            child: PromptedSettings = Field(default_factory=PromptedSettings)

        class ShapedSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="SHAPED_")

            shape: PromptShape | None = None

        class HandledSettings(TaiBaseSettings):
            model_config = SettingsConfigDict(env_prefix="HANDLED_")

            handler: HandlerShape | None = None
            nullable_handler: NullableHandlerShape | None = None

        yield


__all__ = [
    "HANDLER_ENV",
    "NULLABLE_HANDLER_ENV",
    "OTHER_PROMPT_ENV",
    "PARENT_ENV",
    "PROMPT_ENV",
    "SHAPE_ENV",
    "HandlerShape",
    "NullableHandlerShape",
    "PromptShape",
    "prompted_settings_registered",
]
