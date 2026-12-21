"""A pydantic refusal of a tool's arguments in the platform's words: each field and its rule, no value of them."""

from __future__ import annotations

from collections.abc import Mapping
from inspect import Signature
from typing import Any

from pydantic import ValidationError
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.tools.binding.errors import ToolArgumentsRefusedError


def arguments_refused(
    tool_name: str, signature: Signature, arguments: Mapping[str, Any], exc: ValidationError
) -> ToolArgumentsRefusedError:
    """The refusal ``exc`` of ``tool_name``'s ``arguments``, which were validated against ``signature``."""
    return ToolArgumentsRefusedError(tool_name, refusals_text(signature, exc, given=arguments))


__all__ = ["arguments_refused"]
