"""A call's arguments read from what a face was handed, each refusal of their shape worded once for every face.

An unknown key is refused as ``unknown field <place>``, its place the path to it; any other refusal names each field
and its rule.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from tai42_kit.model_refusals import refusals_text, unknown_field_text
from tai42_kit.undeclared_keys import undeclared_key

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.input import ModelCallArguments


def read_arguments[M: ModelCallArguments](model: type[M], given: Mapping[str, Any]) -> M:
    """``given`` read as ``model``; a shape it does not take is refused."""
    try:
        return model.model_validate(given)
    except ValidationError as exc:
        for error in exc.errors():
            unknown = undeclared_key(model, given, error)
            if unknown is not None:
                raise BadRequestError(unknown_field_text(unknown)) from exc
        raise BadRequestError(f"invalid model call: {refusals_text(model, exc)}") from exc


__all__ = ["read_arguments"]
