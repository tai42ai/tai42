"""A tool input that takes no arguments: its model and the schema a server advertises of it."""

from __future__ import annotations

from pydantic import BaseModel
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema

NO_ARGUMENTS_SCHEMA = ArgumentSchema({"type": "object", "properties": {}})


def no_arguments_input_model() -> type[BaseModel]:
    """A fresh tool input model that takes no arguments."""

    class _NoArgs(BaseModel):
        pass

    return _NoArgs
