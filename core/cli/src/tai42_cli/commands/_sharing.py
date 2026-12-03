"""The share and unshare verbs every owned kind's noun carries.

A noun registers its pair with :func:`register_sharing_commands`: ``share <name>`` posts
``{"with": [...]}`` (one ``--with`` per principal) or ``{"with": "*"}`` (``--everyone``) to the
record's ``.../share`` route, and ``unshare <name>`` posts to its ``.../unshare`` route.
"""

# Annotations are evaluated at definition: the verbs' parameter help is built per noun.
import re
from collections.abc import Callable
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import app_context, covers, emit_result, seg


def share_target(principals: list[str] | None, everyone: bool) -> list[str] | str:
    """The share body's ``with``: the principals named, or ``*``; exactly one of the two is given."""
    if everyone == bool(principals):
        raise typer.BadParameter("give one or more --with principals, or --everyone", param_hint="--with/--everyone")
    return "*" if everyone else list(principals or [])


# The one path parameter of a record's route template.
_PATH_PARAMETER = re.compile(r"\{[^{}/]+\}")


def register_sharing_commands(
    app: typer.Typer,
    *,
    group: str,
    noun_with_article: str,
    path: str,
    argument_help: str,
    share_name: str = "share",
    unshare_name: str = "unshare",
    encode: Callable[[Any], str] = seg,
) -> None:
    """Register ``share_name`` and ``unshare_name`` on ``app`` (the ``tai <group>`` noun) for the record ``path`` names.

    ``path`` is the record's route template with one path parameter (``/api/hooks/{name}``); the
    verbs post to ``{path}/share`` and ``{path}/unshare``. ``noun_with_article`` names the record
    in help (``a hook``, ``an agent template``).
    ``encode`` puts the name into the path: one segment, or a multi-segment key for a ``:path``
    parameter.
    """
    share_path = f"{path}/share"
    unshare_path = f"{path}/unshare"

    def _route(template: str, name: str) -> str:
        return _PATH_PARAMETER.sub(lambda _match: encode(name), template, count=1)

    share_help = (
        f"Share {noun_with_article} with the principals named, or with the whole deployment; the owner's act.\n\n"
        f"Example: ``tai {group} {share_name} <name> --with <principal>``"
    )
    unshare_help = (
        f"Return {noun_with_article} to private; the owner's act.\n\nExample: ``tai {group} {unshare_name} <name>``"
    )

    @app.command(share_name, help=share_help)
    @covers(("POST", share_path))
    def share(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help=argument_help)],
        principals: Annotated[
            list[str] | None, typer.Option("--with", help="A principal to share with; repeat for more.")
        ] = None,
        everyone: Annotated[bool, typer.Option("--everyone", help="Share with the whole deployment.")] = False,
    ) -> None:
        ctx_obj = app_context(ctx)
        body = {"with": share_target(principals, everyone)}
        with ctx_obj.client() as client:
            data = client.post(_route(share_path, name), json=body)
        emit_result(ctx_obj, data)

    @app.command(unshare_name, help=unshare_help)
    @covers(("POST", unshare_path))
    def unshare(ctx: typer.Context, name: Annotated[str, typer.Argument(help=argument_help)]) -> None:
        ctx_obj = app_context(ctx)
        with ctx_obj.client() as client:
            data = client.post(_route(unshare_path, name))
        emit_result(ctx_obj, data)
