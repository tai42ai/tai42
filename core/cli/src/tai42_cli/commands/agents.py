"""``tai agents`` — the agents, the installed agent kinds and the installed skills.

Thin wrappers over the ``/api/agents*``, ``/api/agent-defaults``, ``/api/agent-kinds`` and ``/api/skills`` routes.
``create``, ``save-version`` and ``validate`` send a template document less the members the platform resolves.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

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
from tai42_cli.render import print_json, print_records

app = typer.Typer(
    name="agents",
    help="Manage agents and list the installed agent kinds and skills.",
    no_args_is_help=True,
)

_AgentName = Annotated[str, typer.Argument(help="Agent name.")]
_Body = Annotated[
    str | None,
    typer.Option(
        "--body",
        help="The template document as a JSON object: name, kind, instructions, and optionally environment, skills, "
        "kind_folders, tools, retry, sandbox_profile, keep_running, retention_seconds, kind_settings and conversions. "
        "Every files member of skills and kind_folders, and the version and source of a skills entry that names an "
        "item, are left out of what is sent: the platform resolves them.",
    ),
]
_BodyFile = Annotated[
    str | None,
    typer.Option("--body-file", help="Read the --body JSON object from a file, or from stdin when the path is '-'."),
]


def _less_platform_members(entry: Any, *, takes_item: bool) -> Any:
    """A stored folder's entry without the members a save resolves; what is no object is returned as given."""
    if not isinstance(entry, Mapping):
        return entry
    resolved = {"files"}
    if takes_item and entry.get("item") is not None:
        resolved |= {"version", "source"}
    return {member: value for member, value in entry.items() if member not in resolved}


def _template_document(body: str | None, body_file: str | None) -> dict[str, Any]:
    """The template document given, less the platform's members; exactly one of the two sources is given."""
    document = load_json_object_arg(body, body_file, param_hint="--body", file_param_hint="--body-file")
    if document is None:
        raise typer.BadParameter("give one of --body or --body-file", param_hint="--body/--body-file")
    for member, takes_item in (("skills", True), ("kind_folders", False)):
        entries = document.get(member)
        if isinstance(entries, list):
            document[member] = [_less_platform_members(entry, takes_item=takes_item) for entry in entries]
    return document


@app.command("list")
@covers(("GET", "/api/agents"))
def list_agents(ctx: typer.Context) -> None:
    """List the agents you may read.

    Example: ``tai agents list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agents")
    if ctx_obj.json_output:
        print_json(data)
        return
    rows = [{**row, "active_version": row["version"]} for row in data["items"]]
    print_records(rows, ["name", "kind", "active_version", "owner", "visibility", "enabled"], json_output=False)


@app.command("get")
@covers(("GET", "/api/agents/{name}"))
def get_agent(ctx: typer.Context, name: _AgentName) -> None:
    """Show an agent's active version.

    Example: ``tai agents get assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/agents/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("get-version")
@covers(("GET", "/api/agents/{name}/versions/{version}"))
def get_version(
    ctx: typer.Context,
    name: _AgentName,
    version: Annotated[int, typer.Argument(help="Version number.")],
) -> None:
    """Show one version of an agent.

    Example: ``tai agents get-version assistant 2``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/agents/{seg(name)}/versions/{seg(version)}")
    if not ctx_obj.json_output:
        # The document's own fields are the table's rows, as ``get`` prints them.
        document = data["body"]
        facts = {field: value for field, value in data.items() if field != "body"}
        data = {**facts, **document}
    emit_result(ctx_obj, data)


@app.command("create")
@covers(("POST", "/api/agents"))
def create_agent(ctx: typer.Context, body: _Body = None, body_file: _BodyFile = None) -> None:
    r"""Create an agent from a template document.

    Exactly one of ``--body`` or ``--body-file`` is required.

    Example: ``tai agents create \
    --body '{"name":"assistant","kind":"my-kind","instructions":"Be brief."}'``
    """
    ctx_obj = app_context(ctx)
    document = _template_document(body, body_file)
    with ctx_obj.client() as client:
        data = client.post("/api/agents", json=document)
    emit_result(ctx_obj, data)


@app.command("save-version")
@covers(("POST", "/api/agents/{name}/versions"))
def save_version(ctx: typer.Context, name: _AgentName, body: _Body = None, body_file: _BodyFile = None) -> None:
    """Save a new version of an agent.

    Start from the ``body`` that ``tai agents get-version <name> <version> --json`` prints.

    Exactly one of ``--body`` or ``--body-file`` is required. The document's name may be left out; one that differs
    from the agent named is refused.

    Example: ``tai agents save-version assistant --body-file assistant.json``
    """
    ctx_obj = app_context(ctx)
    document = _template_document(body, body_file)
    given = document.pop("name", name)
    if given != name:
        raise typer.BadParameter(
            f"the document's name is {given!r}, the agent named is {name!r}", param_hint="--body/--body-file"
        )
    with ctx_obj.client() as client:
        data = client.post(f"/api/agents/{seg(name)}/versions", json=document)
    emit_result(ctx_obj, data)


@app.command("validate")
@covers(("POST", "/api/agents/validate"))
def validate_agent(ctx: typer.Context, body: _Body = None, body_file: _BodyFile = None) -> None:
    """Validate a template document without saving it.

    Exactly one of ``--body`` or ``--body-file`` is required. The document's name is not checked.

    Example: ``tai agents validate --body-file assistant.json``
    """
    ctx_obj = app_context(ctx)
    document = _template_document(body, body_file)
    document.pop("name", None)
    with ctx_obj.client() as client:
        data = client.post("/api/agents/validate", json=document)
    emit_result(ctx_obj, data)


@app.command("versions")
@covers(("GET", "/api/agents/{name}/versions"))
def list_versions(ctx: typer.Context, name: _AgentName) -> None:
    """List an agent's versions.

    Example: ``tai agents versions assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/agents/{seg(name)}/versions")
    emit_records(ctx_obj, data, ["version", "tags", "created_at", "is_current"])


@app.command("rollback")
@covers(("POST", "/api/agents/{name}/rollback"))
def rollback_agent(
    ctx: typer.Context,
    name: _AgentName,
    version: Annotated[int, typer.Argument(help="The version to make active.")],
) -> None:
    """Make an older version of an agent the active one.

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
    name: _AgentName,
    new_name: Annotated[str, typer.Argument(help="The agent's new name.")],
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
def delete_agent(ctx: typer.Context, name: _AgentName) -> None:
    """Delete an agent that has no open session.

    Example: ``tai agents delete assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/agents/{seg(name)}")
    emit_result(ctx_obj, data)


@app.command("set-version-tags")
@covers(("PUT", "/api/agents/{name}/versions/{version}/tags"))
def set_version_tags(
    ctx: typer.Context,
    name: _AgentName,
    version: Annotated[int, typer.Argument(help="Version number.")],
    tags: Annotated[
        list[str] | None, typer.Option("--tag", help="A tag to set; repeat for more. None given clears the tags.")
    ] = None,
) -> None:
    r"""Set the tags of one version of an agent.

    Example: ``tai agents set-version-tags assistant 2 --tag stable \
    --tag reviewed``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.put(f"/api/agents/{seg(name)}/versions/{seg(version)}/tags", json={"tags": list(tags or [])})
    emit_result(ctx_obj, data)


@app.command("defaults")
@covers(("GET", "/api/agent-defaults"))
def agent_defaults(ctx: typer.Context) -> None:
    """Show the deployment's default tools for an agent.

    Example: ``tai agents defaults``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agent-defaults")
    emit_result(ctx_obj, data)


@app.command("kinds")
@covers(("GET", "/api/agent-kinds"))
def list_kinds(ctx: typer.Context) -> None:
    """List the installed agent kinds.

    Example: ``tai agents kinds``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/agent-kinds")
    emit_records(
        ctx_obj,
        data,
        ["name", "description", "capabilities", "skills_path", "signin_connector"],
        items_key="items",
    )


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
    noun_with_article="an agent",
    path="/api/agents/{name}",
    argument_help="Agent name.",
)
