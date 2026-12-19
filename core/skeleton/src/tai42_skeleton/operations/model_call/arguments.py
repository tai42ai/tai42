"""A call's arguments read from what a face was handed, every refusal of their shape named.

Unknown keys alone are refused as ``unknown field <place>`` each, the place the path to the key; any other refusal
opens with this module's prefix.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from tai42_kit.model_refusals import read_refusals

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.input import ModelCallArguments


def read_arguments[M: ModelCallArguments](model: type[M], given: Mapping[str, Any]) -> M:
    """``given`` read as ``model``; a shape it does not take is refused."""
    try:
        return model.model_validate(given)
    except ValidationError as exc:
        refusals = read_refusals(model, exc, given)
        prefix = "" if refusals.unknown_fields_alone else "invalid model call: "
        raise BadRequestError(prefix + refusals.text) from exc


__all__ = ["read_arguments"]
