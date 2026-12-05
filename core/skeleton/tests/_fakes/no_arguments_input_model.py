"""A tool input model that takes no arguments."""

from __future__ import annotations

from pydantic import BaseModel


def no_arguments_input_model() -> type[BaseModel]:
    """A fresh tool input model that takes no arguments."""

    class _NoArgs(BaseModel):
        pass

    return _NoArgs
