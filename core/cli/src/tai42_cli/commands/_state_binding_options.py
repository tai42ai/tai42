"""The ``--state-binding`` / ``--state-binding-file`` options every command that sets a door's state binding takes."""

from __future__ import annotations

from typing import Annotated, Any

import typer

from tai42_cli.commands._common import load_json_object_arg

_STATE_BINDING_HELP = 'The state binding as a JSON object: {"states": [...]}.'
_STATE_BINDING_FILE_HELP = (
    "Read the state binding JSON object from a file, or from stdin when the path is '-'. "
    "Mutually exclusive with --state-binding."
)

StateBindingOption = Annotated[str | None, typer.Option("--state-binding", help=_STATE_BINDING_HELP)]
StateBindingFileOption = Annotated[str | None, typer.Option("--state-binding-file", help=_STATE_BINDING_FILE_HELP)]


def load_state_binding(inline: str | None, file: str | None) -> dict[str, Any] | None:
    """The state binding given inline or in a file (``-`` = stdin); ``None`` when neither is given."""
    return load_json_object_arg(inline, file, param_hint="--state-binding", file_param_hint="--state-binding-file")
