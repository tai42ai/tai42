"""``tai completion`` — install shell completion for the tai CLI."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

import typer
from typer._completion_classes import completion_init
from typer._completion_shared import get_completion_script

from tai42_cli.render import write_text

app = typer.Typer(
    name="completion",
    help="Install shell completion for the tai CLI.",
    no_args_is_help=True,
)

# The program name the generated script completes, and the env var the program reads to
# switch into completion mode — derived from that name (``_<PROG>_COMPLETE``).
_PROG_NAME = "tai"
_COMPLETE_VAR = "_TAI_COMPLETE"

# The program answers a script's instruction through the shells registered here; typer itself
# registers them only for an app that carries its own ``--install-completion`` option.
completion_init()


class Shell(StrEnum):
    """Shells the CLI can emit a completion script for."""

    bash = "bash"
    zsh = "zsh"
    fish = "fish"


@app.command("install")
def install(shell: Annotated[Shell, typer.Argument(help="Shell to emit a completion script for.")]) -> None:
    """Emit a shell completion script for the tai CLI.

    Pipe it into the shell's completion directory, e.g.
    ``tai completion install bash > /etc/bash_completion.d/tai``.
    """
    write_text(get_completion_script(prog_name=_PROG_NAME, complete_var=_COMPLETE_VAR, shell=shell.value))
