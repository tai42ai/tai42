"""``tai agents`` — the agent templates, the installed agent kinds, and the one-shot agents' runs.

Thin wrappers over the ``/api/agents*``, ``/api/agent-defaults`` and ``/api/agent-kinds`` routes.
``list`` prints the one list of templates; ``kinds`` the installed agent kinds. The run doors are SSE
streams, so ``run`` and ``authored-run`` render each ``StreamEvent`` frame as it arrives. Creating an authored agent
is a preset over a spec-runnable agent — ``tai presets create --base-tool <agent>`` writes it
through the shared preset route.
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
    stream_frames,
)
from tai42_cli.commands._sharing import register_sharing_commands

app = typer.Typer(
    name="agents",
    help="Manage agent templates, list the installed agent kinds, and run agents.",
    no_args_is_help=True,
)

_TEMPLATE_HELP = (
    "The template's fields as a JSON object: kind, instructions, and optionally environment, skills, tools, "
    "network, keep_running and kind_settings."
)
_TEMPLATE_FILE_HELP = "Read the template's fields JSON object from a file, or from stdin when the path is '-'."

_INPUT_FILE_HELP = (
    "Read the agent input JSON object from a file, or from stdin when the path is '-', instead of putting a secret "
    "on the command line (a value on argv leaks via ps and shell history). Mutually exclusive with --input."
)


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


register_sharing_commands(
    app,
    group="agents",
    noun_with_article="an agent template",
    path="/api/agents/{name}",
    argument_help="Agent template name.",
)


@app.command("spec-runnable")
@covers(("GET", "/api/agents/spec-runnable"))
def list_spec_runnable(ctx: typer.Context) -> None:
    """List the spec-runnable (authorable) agents.

    Example: ``tai agents spec-runnable``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agents/spec-runnable")
    emit_records(ctx_obj, data, route=("GET", "/api/agents/spec-runnable"))


@app.command("run")
@covers(("POST", "/api/agents/{name}/runs"))
def run_agent(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Agent registration name.")],
    input_json: Annotated[str | None, typer.Option("--input", help="The agent input as a JSON object.")] = None,
    input_file: Annotated[str | None, typer.Option("--input-file", help=_INPUT_FILE_HELP)] = None,
) -> None:
    """Stream a run of an agent, one event frame at a time.

    Exactly one of ``--input`` or ``--input-file`` is required.

    Example: ``tai agents run researcher --input '{"query":"weather"}'``
    """
    ctx_obj = app_context(ctx)
    body = load_json_object_arg(input_json, input_file, param_hint="--input", file_param_hint="--input-file")
    if body is None:
        raise typer.BadParameter("give one of --input or --input-file", param_hint="--input/--input-file")
    stream_frames(ctx_obj, "POST", f"/api/agents/{seg(name)}/runs", json_body=body)


@app.command("authored-run")
@covers(("POST", "/api/agents/authored/{name}/runs"))
def run_authored_agent(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Authored-agent (preset) name.")],
    input_json: Annotated[
        str | None, typer.Option("--input", help="The non-baked agent input as a JSON object.")
    ] = None,
    input_file: Annotated[str | None, typer.Option("--input-file", help=_INPUT_FILE_HELP)] = None,
) -> None:
    """Stream a run of an authored agent (a preset baked over a spec-runnable agent).

    Exactly one of ``--input`` or ``--input-file`` is required.

    Example: ``tai agents authored-run my_researcher --input '{"query":"weather"}'``
    """
    ctx_obj = app_context(ctx)
    body = load_json_object_arg(input_json, input_file, param_hint="--input", file_param_hint="--input-file")
    if body is None:
        raise typer.BadParameter("give one of --input or --input-file", param_hint="--input/--input-file")
    stream_frames(ctx_obj, "POST", f"/api/agents/authored/{seg(name)}/runs", json_body=body)
