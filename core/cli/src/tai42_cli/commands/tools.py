"""``tai tools`` — inspect and run registered tools, and manage their extensions.

Thin wrappers over the ``/api/tools*``, ``/api/run-tool``, ``/api/tool-runs*`` and
per-tool ``/api/tools/{name}/extensions`` routes. Per-tool extension operations
live here (the global extension catalog is ``tai extensions list``).
"""

from __future__ import annotations

from typing import Annotated

import typer
from tai42_contract.tools import RetryLevel

from tai42_cli.commands._common import (
    app_context,
    covers,
    emit_records,
    emit_result,
    load_kwargs_arg,
    parse_extension_combo,
    seg,
)
from tai42_cli.commands._retry_option import RETRY_HELP

app = typer.Typer(
    name="tools",
    help="Inspect and run registered tools.",
    no_args_is_help=True,
)

_KWARGS_HELP = "Tool arguments as a JSON object."
_KW_HELP = "A key=value tool argument (repeatable; value parsed as JSON)."
_SUBJECT_KIND_HELP = "The subject kind an async park of this run indexes under (e.g. 'thread')."
_SUBJECT_KEY_HELP = "The subject key an async park of this run indexes under."
_SUBJECT_TARGET_HELP = "The subject's target scope name an async park of this run indexes under."


def _subject_arg(
    subject_kind: str | None, subject_key: str | None, subject_target: str | None
) -> dict[str, str] | None:
    """The tool-run subject built from the ``--subject-*`` options, or ``None`` when none is given.

    The three name the addressed subject an async park of the run indexes under; the target scope is
    the tool being run (``target_kind="tool"``). They are given together or all omitted; a partial
    set is a loud refusal.
    """
    if subject_kind is None and subject_key is None and subject_target is None:
        return None
    if not (subject_kind and subject_key and subject_target):
        raise typer.BadParameter("--subject-kind, --subject-key and --subject-target must be given together")
    return {"target_kind": "tool", "target_name": subject_target, "kind": subject_kind, "key": subject_key}


def _tool_call_body(
    name: str,
    kwargs: str | None,
    kwargs_file: str | None,
    kw: list[str] | None,
    subject: dict[str, str] | None,
    retry: RetryLevel | None,
) -> dict[str, object]:
    """The body of a call of the tool ``name``; a subject or a retry choice not given is left out."""
    arguments = load_kwargs_arg(
        kwargs, kwargs_file, kw, param_hint="--kwargs", file_param_hint="--kwargs-file", kw_param_hint="--kw"
    )
    body: dict[str, object] = {"tool_name": name, "arguments": arguments}
    if subject is not None:
        body["subject"] = subject
    if retry is not None:
        body["retry"] = retry.value
    return body


_KWARGS_FILE_HELP = (
    "Read the tool arguments JSON object from a file, or from stdin when the path is '-', instead of putting a "
    "secret on the command line (a value on argv leaks via ps and shell history). Mutually exclusive with --kwargs; "
    "--kw pairs still override its keys."
)


@app.command("list")
@covers(("GET", "/api/tools"))
def list_tools(ctx: typer.Context) -> None:
    """List the names of the tools you can reach.

    Example: ``tai tools list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/tools")
    emit_records(ctx_obj, data, route=("GET", "/api/tools"))


@app.command("tags")
@covers(("GET", "/api/tools/tags"))
def tool_tags(ctx: typer.Context) -> None:
    """List each tool's description, native tags, visibility and badges.

    Example: ``tai tools tags``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/tools/tags")
    emit_records(ctx_obj, data, route=("GET", "/api/tools/tags"))


@app.command("schema")
@covers(("GET", "/api/tools/{tool_name}/schema"))
def tool_schema(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Tool name.")]) -> None:
    """Get one tool's input/output schema.

    Example: ``tai tools schema my_tool``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/tools/{seg(name)}/schema")
    emit_result(ctx_obj, data)


@app.command("schemas")
@covers(("GET", "/api/tools-schema"))
def tools_schema(ctx: typer.Context) -> None:
    """Get the input/output schema of every tool you can reach.

    Example: ``tai tools schemas --json``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/tools-schema")
    emit_result(ctx_obj, data)


@app.command("run")
@covers(("POST", "/api/run-tool"))
def run_tool(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Tool name.")],
    kwargs: Annotated[str | None, typer.Option("--kwargs", help=_KWARGS_HELP)] = None,
    kwargs_file: Annotated[str | None, typer.Option("--kwargs-file", help=_KWARGS_FILE_HELP)] = None,
    kw: Annotated[list[str] | None, typer.Option("--kw", help=_KW_HELP)] = None,
    subject_kind: Annotated[str | None, typer.Option("--subject-kind", help=_SUBJECT_KIND_HELP)] = None,
    subject_key: Annotated[str | None, typer.Option("--subject-key", help=_SUBJECT_KEY_HELP)] = None,
    subject_target: Annotated[str | None, typer.Option("--subject-target", help=_SUBJECT_TARGET_HELP)] = None,
    retry: Annotated[RetryLevel | None, typer.Option("--retry", help=RETRY_HELP)] = None,
) -> None:
    """Run a registered tool synchronously and print its run answer: ``{kind: result|asks|parked|none, …}``.

    Example: ``tai tools run add --kw a=1 --kw b=2``
    """
    ctx_obj = app_context(ctx)
    body = _tool_call_body(
        name, kwargs, kwargs_file, kw, _subject_arg(subject_kind, subject_key, subject_target), retry
    )
    with ctx_obj.client() as client:
        data = client.post("/api/run-tool", json=body)
    emit_result(ctx_obj, data)


_TARGET_HELP = "A worker to restrict the fan-out to (repeatable)."


@app.command("reload")
@covers(("POST", "/api/tools/reload"))
def reload_tool(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help='Tool kind (e.g. "preset").')],
    name: Annotated[str, typer.Argument(help="Tool name.")],
    target: Annotated[list[str] | None, typer.Option("--target", help=_TARGET_HELP)] = None,
) -> None:
    """Re-register one app tool from its stored definition, fanning out to the fleet.

    Example: ``tai tools reload preset my_tool``
    """
    ctx_obj = app_context(ctx)
    targets = list(target) if target else None
    with ctx_obj.client() as client:
        data = client.post("/api/tools/reload", json={"kind": kind, "name": name, "targets": targets})
    emit_result(ctx_obj, data)


@app.command("remove")
@covers(("POST", "/api/tools/remove"))
def remove_tool(
    ctx: typer.Context,
    kind: Annotated[str, typer.Argument(help='Tool kind (e.g. "preset").')],
    name: Annotated[str, typer.Argument(help="Tool name.")],
    target: Annotated[list[str] | None, typer.Option("--target", help=_TARGET_HELP)] = None,
) -> None:
    """Remove one app tool from the live registry, fanning out to the fleet.

    Example: ``tai tools remove preset my_tool``
    """
    ctx_obj = app_context(ctx)
    targets = list(target) if target else None
    with ctx_obj.client() as client:
        data = client.post("/api/tools/remove", json={"kind": kind, "name": name, "targets": targets})
    emit_result(ctx_obj, data)


@app.command("extensions")
@covers(("GET", "/api/tools/{name}/extensions"))
def tool_extensions(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Tool name.")]) -> None:
    """Show a tool's applied extension combos and the available catalog.

    Example: ``tai tools extensions my_tool``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/tools/{seg(name)}/extensions")
    emit_result(ctx_obj, data)


@app.command("apply")
@covers(("POST", "/api/tools/{name}/extensions"))
def apply_extensions(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Tool name.")],
    combo: Annotated[
        list[str] | None,
        typer.Option(
            "--combo",
            help=(
                "One extension combo as a JSON array of elements (repeatable). Each element is an "
                'extension name (\'"chain"\') or a {"name","config"} object binding config to it '
                '(e.g. \'[{"name":"output_schema","config":{"schema":{"type":"object"}}}]\'). '
                "Passing no --combo clears the tool's extensions."
            ),
        ),
    ] = None,
) -> None:
    r"""Set a tool's full list of extension combos (lossless multi-combo write).

    Each ``--combo`` is one combo, written as a JSON array of extension elements;
    repeat it to author several combos at once. An element is a bare extension
    name or a ``{"name", "config"}`` object binding author config, so per-element
    config (e.g. an ``output_schema`` combo's schema) round-trips losslessly.
    Passing no ``--combo`` clears every combo.

    Example: ``tai tools apply my_tool --combo '["chain","batch"]' \
    --combo '["chain"]'``
    """
    ctx_obj = app_context(ctx)
    combos = [parse_extension_combo(raw, param_hint="--combo") for raw in (combo or [])]
    with ctx_obj.client() as client:
        data = client.post(f"/api/tools/{seg(name)}/extensions", json={"combos": combos})
    emit_result(ctx_obj, data)


_COMBO_CHANGE_HELP = (
    "One extension combo as a JSON array of elements (repeatable). Each element is an "
    'extension name (\'"chain"\') or a {"name","config"} object binding config to it '
    '(e.g. \'[{"name":"output_schema","config":{"schema":{"type":"object"}}}]\').'
)


def _change_combos(
    ctx: typer.Context, name: str, *, add: list[str] | None = None, remove: list[str] | None = None
) -> None:
    """Send one change of the extension combos of ``name``, each given as its ``--combo`` text."""
    ctx_obj = app_context(ctx)
    change = {
        side: [parse_extension_combo(raw, param_hint="--combo") for raw in given or []]
        for side, given in (("add", add), ("remove", remove))
    }
    with ctx_obj.client() as client:
        data = client.post(f"/api/tools/{seg(name)}/extensions/combos", json=change)
    emit_result(ctx_obj, data)


@app.command("extensions-add")
@covers(("POST", "/api/tools/{name}/extensions/combos"))
def extensions_add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Tool name.")],
    combo: Annotated[list[str] | None, typer.Option("--combo", help=_COMBO_CHANGE_HELP)] = None,
) -> None:
    """Attach one or more extension combos to a tool, leaving its others in place.

    Each ``--combo`` is one combo to append; repeat it to add several. Adding a
    combo the tool already carries is refused by the server (400).

    Example: ``tai tools extensions-add my_tool --combo '["chain","batch"]'``
    """
    _change_combos(ctx, name, add=combo)


@app.command("extensions-remove")
@covers(("POST", "/api/tools/{name}/extensions/combos"))
def extensions_remove(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Tool name.")],
    combo: Annotated[list[str] | None, typer.Option("--combo", help=_COMBO_CHANGE_HELP)] = None,
) -> None:
    """Detach one or more extension combos from a tool, leaving its others in place.

    Each ``--combo`` is one combo to drop; repeat it to remove several. Removing a
    combo the tool does not carry is refused by the server (404).

    Example: ``tai tools extensions-remove my_tool --combo '["chain","batch"]'``
    """
    _change_combos(ctx, name, remove=combo)


# -- Background tool runs (``tai tools runs ...``) ---------------------------

runs_app = typer.Typer(
    name="runs",
    help="Submit and inspect background (detached) tool runs.",
    no_args_is_help=True,
)
app.add_typer(runs_app, name="runs")


@runs_app.command("submit")
@covers(("POST", "/api/tool-runs"))
def submit_run(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Tool name.")],
    kwargs: Annotated[str | None, typer.Option("--kwargs", help=_KWARGS_HELP)] = None,
    kwargs_file: Annotated[str | None, typer.Option("--kwargs-file", help=_KWARGS_FILE_HELP)] = None,
    kw: Annotated[list[str] | None, typer.Option("--kw", help=_KW_HELP)] = None,
    subject_kind: Annotated[str | None, typer.Option("--subject-kind", help=_SUBJECT_KIND_HELP)] = None,
    subject_key: Annotated[str | None, typer.Option("--subject-key", help=_SUBJECT_KEY_HELP)] = None,
    subject_target: Annotated[str | None, typer.Option("--subject-target", help=_SUBJECT_TARGET_HELP)] = None,
    retry: Annotated[RetryLevel | None, typer.Option("--retry", help=RETRY_HELP)] = None,
) -> None:
    """Submit a tool for background execution and print its run id.

    Example: ``tai tools runs submit slow_tool --kw n=100``
    """
    ctx_obj = app_context(ctx)
    body = _tool_call_body(
        name, kwargs, kwargs_file, kw, _subject_arg(subject_kind, subject_key, subject_target), retry
    )
    with ctx_obj.client() as client:
        data = client.post("/api/tool-runs", json=body)
    emit_result(ctx_obj, data)


@runs_app.command("get")
@covers(("GET", "/api/tool-runs/{run_id}"))
def get_run(ctx: typer.Context, run_id: Annotated[str, typer.Argument(help="Run id.")]) -> None:
    """Get a background tool run's status and result.

    Example: ``tai tools runs get abc123``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/tool-runs/{seg(run_id)}")
    emit_result(ctx_obj, data)


@runs_app.command("list")
@covers(("GET", "/api/tool-runs"))
def list_runs(ctx: typer.Context, name: Annotated[str, typer.Argument(help="Tool name.")]) -> None:
    """List the recent background runs for a tool.

    Example: ``tai tools runs list slow_tool``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/tool-runs", params={"tool_name": name})
    emit_records(ctx_obj, data, route=("GET", "/api/tool-runs"))
