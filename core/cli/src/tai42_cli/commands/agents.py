"""``tai agents`` — the agent templates, the installed agent kinds and the installed skills.

Thin wrappers over the ``/api/agents*``, ``/api/agent-defaults``, ``/api/agent-kinds`` and ``/api/skills`` routes.
``list`` prints the one list of templates; ``kinds`` the installed agent kinds; ``skills`` the installed skills.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    load_json_object_arg,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="agents",
    help="Manage agent templates and list the installed agent kinds and skills.",
    no_args_is_help=True,
)

_TEMPLATE_HELP = (
    "The template's fields as a JSON object: kind, instructions, and optionally environment, skills, kind_folders, "
    "tools, network, keep_running and kind_settings."
)
_TEMPLATE_FILE_HELP = "Read the template's fields JSON object from a file, or from stdin when the path is '-'."


@app.command("list")
@covers(("GET", "/api/agents"))
def list_agents(ctx: typer.Context) -> None:
    """List the agent templates in your reach, each with its kind, newest version, owner, visibility and enabled flag.

    Example: ``tai agents list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agents")
    emit_records(ctx_obj, data, route=("GET", "/api/agents"))


@app.command("get")
@covers(("GET", "/api/agents/{name}"))
def get_agent(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Agent template name.")]) -> None:
    """Get an agent template's active version and its ownership fields.

    Example: ``tai agents get assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/agents/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("create")
@covers(("POST", "/api/agents"))
def create_agent(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Agent template name.")],
    template: Annotated[str | None, typer.Option("--template", help=_TEMPLATE_HELP)] = None,
    template_file: Annotated[str | None, typer.Option("--template-file", help=_TEMPLATE_FILE_HELP)] = None,
) -> None:
    """Create version 1 of an agent template.

    Exactly one of ``--template`` or ``--template-file`` is required.

    Example: ``tai agents create assistant --template '{"kind":"my-kind","instructions":"Be brief."}'``
    """
    ctx_obj = app_context(ctx)
    fields = load_json_object_arg(template, template_file, param_hint="--template", file_param_hint="--template-file")
    if fields is None:
        raise typer.BadParameter("give one of --template or --template-file", param_hint="--template/--template-file")
    with ctx_obj.client() as client:
        data = client.post("/api/agents", json={**fields, "name": name})
    emit_result(ctx_obj, data)


@app.command("versions")
@covers(("GET", "/api/agents/{name}/versions"))
def list_versions(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Agent template name.")]) -> None:
    """List an agent template's versions, the active one marked.

    Example: ``tai agents versions assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/agents/{seg(name)}/versions")
    emit_records(ctx_obj, data, route=("GET", "/api/agents/{name}/versions"))


@app.command("rollback")
@covers(("POST", "/api/agents/{name}/rollback"))
def rollback_agent(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Agent template name.")],
    version: Annotated[int, typer.Argument(help="The version to make active.")],
) -> None:
    """Make an existing version of an agent template the active one.

    Example: ``tai agents rollback assistant 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/agents/{seg(name)}/rollback", json={"version": version})
    emit_result(ctx_obj, data)


@app.command("rename")
@covers(("POST", "/api/agents/{name}/rename"))
def rename_agent(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Agent template name.")],
    new_name: Annotated[str, typer.Argument(help="The template's new name.")],
) -> None:
    """Rename an agent that has no open session.

    Its versions, tags and sharing move with it.

    Example: ``tai agents rename assistant helper``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.post(f"/api/agents/{seg(name)}/rename", json={"new_name": new_name})
    emit_result(ctx_obj, data)


@app.command("delete")
@covers(("DELETE", "/api/agents/{name}"))
def delete_agent(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Agent template name.")]) -> None:
    """Delete an agent that has no open session.

    Example: ``tai agents delete assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/agents/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("defaults")
@covers(("GET", "/api/agent-defaults"))
def agent_defaults(ctx: typer.Context) -> None:
    """Print the default tools a template without ``tools`` takes and the default agent file's text.

    Example: ``tai agents defaults``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agent-defaults")
    emit_result(ctx_obj, data)


@app.command("kinds")
@covers(("GET", "/api/agent-kinds"))
def list_kinds(ctx: typer.Context) -> None:
    """List the installed agent kinds, each with its description, skills path and sign-in connector.

    Example: ``tai agents kinds``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agent-kinds")
    emit_records(ctx_obj, data, route=("GET", "/api/agent-kinds"))


@app.command("skills")
@covers(("GET", "/api/skills"))
def list_skills(ctx: typer.Context) -> None:
    """List the installed skills an agent may name.

    Example: ``tai agents skills``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/skills")
    emit_records(ctx_obj, data, route=("GET", "/api/skills"))


register_sharing_commands(
    app,
    group="agents",
    noun_with_article="an agent template",
    path="/api/agents/{name}",
    argument_help="Agent template name.",
)
