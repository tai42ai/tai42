"""``tai states`` — manage the subject-keyed state store.

Covers ``/api/states*``, ``/api/state-pending-saves*`` and ``/api/state-retention/prune``.

Thin wrappers over the platform state routes: declare, migrate, share and inspect states, attach
templates or check an attach, read/write/erase/fold a subject's record, page a subject's
write audit trail, list a state's consumers, prune expired records, and list, retry or
discard the pending saves written before a reply and applied after it. A record is addressed
by its subject —
``--target-kind``/``--target-name``/``--kind``/``--key`` — and a document/patch/op batch is
read from a JSON ``--data`` string, a ``--file`` path, or stdin.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from tai42_cli.commands._common import (
    PageCursor,
    app_context,
    covers,
    emit_records,
    emit_result,
    parse_json_object,
    parse_json_value,
    parse_json_value_or_file,
    read_json_document,
    read_migration,
    seg,
)
from tai42_cli.commands._sharing import register_sharing_commands
from tai42_cli.context import AppContext
from tai42_cli.render import write_text

app = typer.Typer(name="states", help="Manage the subject-keyed state store.", no_args_is_help=True)


_TARGET_KIND = Annotated[
    str, typer.Option("--target-kind", help="The subject's conversation-target kind (agent/tool).")
]
_TARGET_NAME = Annotated[str, typer.Option("--target-name", help="The subject's conversation-target name.")]
_KIND = Annotated[str, typer.Option("--kind", help="The subject kind (e.g. person, thread).")]
_KEY = Annotated[str, typer.Option("--key", help="The subject key within its kind.")]


def _record_path(name: str, target_kind: str, target_name: str, kind: str, key: str) -> str:
    return f"/api/states/{seg(name)}/records/{seg(target_kind)}/{seg(target_name)}/{seg(kind)}/{seg(key)}"


# -- declarations -------------------------------------------------------------


@app.command("list")
@covers(("GET", "/api/states"))
def list_states(ctx: typer.Context) -> None:
    """List the declared states in your reach."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/states")
    emit_records(ctx_obj, data, route=("GET", "/api/states"))


@app.command("get")
@covers(("GET", "/api/states/{name}"))
def get_state(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """Show a state's declaration, effective schema, attachments and regimes."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(f"/api/states/{seg(name)}"))


@app.command("put")
@covers(("PUT", "/api/states/{name}"))
def put_state(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    data: Annotated[str | None, typer.Option("--data", help="The declaration JSON object.")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the declaration JSON.")] = None,
    migration: Annotated[
        Path | None,
        typer.Option(
            "--migration", help="A file holding the jq program that rewrites every stored record to the new schema."
        ),
    ] = None,
) -> None:
    """Create or re-declare a state from a declaration document, migrating its records with ``--migration``."""
    ctx_obj = app_context(ctx)
    body = {"declaration": read_json_document(data, file)}
    if migration is not None:
        body["migration"] = read_migration(migration)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put(f"/api/states/{seg(name)}", json=body))


@app.command("delete")
@covers(("DELETE", "/api/states/{name}"))
def delete_state(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """Delete a state with its records, attachments and aliases."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.delete(f"/api/states/{seg(name)}"))


@app.command("stats")
@covers(("GET", "/api/states/{name}/stats"))
def state_stats(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """Show a state's record counts (total and per subject kind)."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(f"/api/states/{seg(name)}/stats"))


@app.command("migrations")
@covers(("GET", "/api/states/{name}/migrations"))
def list_state_migrations(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """List the migrations applied to a state's records, newest first."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/states/{seg(name)}/migrations")
    emit_records(ctx_obj, data, route=("GET", "/api/states/{name}/migrations"))


register_sharing_commands(
    app,
    group="states",
    noun_with_article="a state",
    path="/api/states/{name}",
    argument_help="The state name.",
)


# -- attachments --------------------------------------------------------------


@app.command("attachments")
@covers(("GET", "/api/states/{name}/attachments"))
def list_state_attachments(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """List the templates attached on a state."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/states/{seg(name)}/attachments")
    emit_records(ctx_obj, data, route=("GET", "/api/states/{name}/attachments"))


@app.command("get-attachment")
@covers(("GET", "/api/states/{name}/attachments/{template}"))
def get_state_attachment(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
) -> None:
    """Read one template's attachment on a state (404 when it is not attached)."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(f"/api/states/{seg(name)}/attachments/{seg(template)}"))


@app.command("attachment-referees")
@covers(("GET", "/api/states/{name}/attachments/{template}/referees"))
def state_attachment_referees(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
) -> None:
    """List what still binds a template on a state: everything a detach would strand, one per row."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/states/{seg(name)}/attachments/{seg(template)}/referees")
    emit_records(ctx_obj, data, route=("GET", "/api/states/{name}/attachments/{template}/referees"))


_ATTACH_DATA = Annotated[
    str | None, typer.Option("--data", help="The attach body JSON (path/parameters/declarations).")
]
_ATTACH_FILE = Annotated[Path | None, typer.Option("--file", help="A file holding the attach body JSON.")]
_ATTACH_MIGRATION = Annotated[
    Path | None,
    typer.Option(
        "--migration", help="A file holding the jq program that rewrites every stored record to the new schema."
    ),
]


def _attach_body(data: str | None, file: Path | None, migration: Path | None) -> Any:
    body = read_json_document(data, file)
    if migration is not None:
        if not isinstance(body, dict):
            raise typer.BadParameter("the attach body must be a JSON object")
        body["migration"] = read_migration(migration)
    return body


@app.command("attach")
@covers(("PUT", "/api/states/{name}/attachments/{template}"))
def attach_state_template(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
    data: _ATTACH_DATA = None,
    file: _ATTACH_FILE = None,
    migration: _ATTACH_MIGRATION = None,
) -> None:
    """Attach a template on a state at a path, migrating the state's records with ``--migration``."""
    ctx_obj = app_context(ctx)
    body = _attach_body(data, file, migration)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put(f"/api/states/{seg(name)}/attachments/{seg(template)}", json=body))


@app.command("check-attach")
@covers(("POST", "/api/states/{name}/attachments/{template}/check"))
def check_state_attach(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
    data: _ATTACH_DATA = None,
    file: _ATTACH_FILE = None,
    migration: _ATTACH_MIGRATION = None,
) -> None:
    """Check whether an attach would be admitted, without writing it; a refusal is the attach's own.

    Whether each stored record fits the new schema is judged by the attach alone.
    """
    ctx_obj = app_context(ctx)
    body = _attach_body(data, file, migration)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post(f"/api/states/{seg(name)}/attachments/{seg(template)}/check", json=body))


@app.command("update-attachment")
@covers(("PATCH", "/api/states/{name}/attachments/{template}"))
def update_state_attachment(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
    declarations: Annotated[str, typer.Option("--declarations", help="The attachment declaration values JSON object.")],
    options: Annotated[
        str | None,
        typer.Option(
            "--options",
            help=(
                "The reconcile options JSON object passed to the attach reconcilers; the platform's reconciler reads "
                "its `close` key, the close input that closes the records the new declarations orphan."
            ),
        ),
    ] = None,
) -> None:
    """Replace an attachment's declaration values.

    `--options '{"close": {...}}'` closes the open records the new declarations orphan.
    """
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {"declarations": parse_json_object(declarations, param_hint="--declarations")}
    if options is not None:
        body["options"] = parse_json_object(options, param_hint="--options")
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.patch(f"/api/states/{seg(name)}/attachments/{seg(template)}", json=body))


@app.command("detach")
@covers(("DELETE", "/api/states/{name}/attachments/{template}"))
def detach_state_template(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    template: Annotated[str, typer.Argument(help="The template name.")],
    migration: Annotated[
        Path | None,
        typer.Option(
            "--migration",
            help="A file holding the jq program that rewrites every stored record to the schema without the template.",
        ),
    ] = None,
) -> None:
    """Detach a template from a state, migrating the state's records with ``--migration``."""
    ctx_obj = app_context(ctx)
    body = None if migration is None else {"migration": read_migration(migration)}
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.delete(f"/api/states/{seg(name)}/attachments/{seg(template)}", json=body))


# -- subjects + records -------------------------------------------------------


def _emit_held_saves(ctx_obj: AppContext, page: dict[str, Any]) -> None:
    """Print the saves a page of subjects names as held, if any; under ``--json`` the page itself carries them."""
    held = page.get("held")
    if held and not ctx_obj.json_output:
        write_text("Held saves:")
        emit_records(ctx_obj, held, ["save_id", "held_by", "subjects"])


@app.command("subjects")
@covers(("GET", "/api/states/{name}/subjects"))
def list_state_subjects(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    kind: Annotated[str | None, typer.Option("--kind", help="Restrict to one subject kind.")] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """Page the subjects holding a record for a state, then list the held saves.

    A held save's subjects show their last applied data.
    """
    ctx_obj = app_context(ctx)
    params = {k: v for k, v in {"kind": kind, "page_size": page_size, "cursor": cursor}.items() if v is not None}
    with ctx_obj.client() as client:
        data = client.get(f"/api/states/{seg(name)}/subjects", params=params or None)
    emit_records(ctx_obj, data, route=("GET", "/api/states/{name}/subjects"))
    _emit_held_saves(ctx_obj, data)


@app.command("search")
@covers(("POST", "/api/states/{name}/records/search"))
def search_state_records(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    filters: Annotated[str, typer.Option("--filters", help="A JSON object the record document must contain.")],
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """Search a state's records by document containment, then list the held saves.

    A held save's subjects are matched on their last applied data.
    """
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {"filters": parse_json_object(filters, param_hint="--filters")}
    if page_size is not None:
        body["page_size"] = page_size
    if cursor is not None:
        body["cursor"] = cursor
    with ctx_obj.client() as client:
        data = client.post(f"/api/states/{seg(name)}/records/search", json=body)
    emit_records(ctx_obj, data, route=("POST", "/api/states/{name}/records/search"))
    _emit_held_saves(ctx_obj, data)


@app.command("validate")
@covers(("POST", "/api/states/{name}/records/validate"))
def validate_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    data: Annotated[str | None, typer.Option("--data", help="The candidate document JSON.")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the candidate document JSON.")] = None,
) -> None:
    """Check a candidate document against a state's effective schema without storing it."""
    ctx_obj = app_context(ctx)
    body = read_json_document(data, file)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post(f"/api/states/{seg(name)}/records/validate", json=body))


@app.command("check")
@covers(("GET", "/api/states/{name}/records/check"))
def check_state_records(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    kind: Annotated[str | None, typer.Option("--kind", help="Restrict to one subject kind.")] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """Page a state's stored records that do not fit its current effective schema."""
    ctx_obj = app_context(ctx)
    params = {k: v for k, v in {"kind": kind, "page_size": page_size, "cursor": cursor}.items() if v is not None}
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(f"/api/states/{seg(name)}/records/check", params=params or None))


@app.command("read")
@covers(("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"))
def read_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
) -> None:
    """Read a subject's record (null when none exists)."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(_record_path(name, target_kind, target_name, kind, key)))


@app.command("replace")
@covers(("PUT", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"))
def replace_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    data: Annotated[str | None, typer.Option("--data", help="The document JSON.")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the document JSON.")] = None,
) -> None:
    """Replace a subject's whole document."""
    ctx_obj = app_context(ctx)
    body = read_json_document(data, file)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.put(_record_path(name, target_kind, target_name, kind, key), json=body))


@app.command("merge")
@covers(("PATCH", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"))
def merge_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    data: Annotated[str | None, typer.Option("--data", help="The patch JSON.")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the patch JSON.")] = None,
) -> None:
    """Shallow-merge a patch into a subject's document."""
    ctx_obj = app_context(ctx)
    body = read_json_document(data, file)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.patch(_record_path(name, target_kind, target_name, kind, key), json=body))


@app.command("apply")
@covers(("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/deltas"))
def apply_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    data: Annotated[str | None, typer.Option("--data", help="A JSON array of ops (or {ops, op_id}).")] = None,
    file: Annotated[Path | None, typer.Option("--file", help="A file holding the ops JSON.")] = None,
    op_id: Annotated[str | None, typer.Option("--op-id", help="An idempotency key for the batch.")] = None,
) -> None:
    """Apply an ordered op batch to a subject's document."""
    ctx_obj = app_context(ctx)
    payload = read_json_document(data, file)
    if isinstance(payload, dict) and "ops" in payload:
        body = {"ops": payload["ops"], "op_id": payload.get("op_id", op_id)}
    else:
        body = {"ops": payload, "op_id": op_id}
    with ctx_obj.client() as client:
        emit_result(
            ctx_obj, client.post(f"{_record_path(name, target_kind, target_name, kind, key)}/deltas", json=body)
        )


# -- template_jq --------------------------------------------------------------
# ``tai states template-jq`` — the record-level jq programs a state's attached templates
# declare. ``eval`` runs an input-purpose program (GET, read-only); ``apply`` runs an
# update-purpose program (POST). ``<program>`` is unqualified or ``<template>.<name>``.
template_jq_app = typer.Typer(
    name="template-jq", help="Evaluate/apply a state's template_jq programs.", no_args_is_help=True
)
app.add_typer(template_jq_app)


@template_jq_app.command("eval")
@covers(("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/template-jq/{program}"))
def eval_state_template_jq(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    program: Annotated[str, typer.Argument(help="The template_jq program name (or <template>.<name>).")],
    param: Annotated[
        list[str] | None,
        typer.Option("--param", help="An input-program parameter as key=<json> (repeatable)."),
    ] = None,
) -> None:
    """Evaluate an input-purpose template_jq program for a subject."""
    ctx_obj = app_context(ctx)
    params: dict[str, str] = {}
    for item in param or []:
        if "=" not in item:
            raise typer.BadParameter(f"--param must be key=<json>, got {item!r}")
        pkey, raw = item.split("=", 1)
        parse_json_value(raw, param_hint=f"--param {pkey}")  # fail early on non-JSON
        params[pkey] = raw
    path = f"{_record_path(name, target_kind, target_name, kind, key)}/template-jq/{seg(program)}"
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.get(path, params=params or None))


@template_jq_app.command("apply")
@covers(("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/template-jq/{program}"))
def apply_state_template_jq(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    program: Annotated[str, typer.Argument(help="The template_jq program name (or <template>.<name>).")],
    input_: Annotated[
        str | None,
        typer.Option("--input", help="The program's input as JSON, or @<file> to read it from a file."),
    ] = None,
    op_id: Annotated[str | None, typer.Option("--op-id", help="An idempotency key for the apply.")] = None,
) -> None:
    """Apply an update-purpose template_jq program to a subject's record."""
    ctx_obj = app_context(ctx)
    body: dict[str, Any] = {}
    if input_ is not None:
        body["input"] = parse_json_value_or_file(input_, param_hint="--input")
    if op_id is not None:
        body["op_id"] = op_id
    path = f"{_record_path(name, target_kind, target_name, kind, key)}/template-jq/{seg(program)}"
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post(path, json=body))


@app.command("erase")
@covers(("DELETE", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"))
def erase_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
) -> None:
    """Erase a subject's record."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.delete(_record_path(name, target_kind, target_name, kind, key)))


@app.command("fold")
@covers(("POST", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/fold"))
def fold_state_record(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    into: Annotated[str, typer.Option("--into", help="The canonical subject JSON {target_kind,target_name,kind,key}.")],
    mode: Annotated[str, typer.Option("--mode", help="The fold mode.")],
) -> None:
    """Fold this subject's record into another canonical subject."""
    ctx_obj = app_context(ctx)
    body = {"into": parse_json_object(into, param_hint="--into"), "mode": mode}
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post(f"{_record_path(name, target_kind, target_name, kind, key)}/fold", json=body))


@app.command("writes")
@covers(("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/writes"))
def list_state_writes(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="The state name.")],
    target_kind: _TARGET_KIND,
    target_name: _TARGET_NAME,
    kind: _KIND,
    key: _KEY,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """Page a subject's write audit trail."""
    ctx_obj = app_context(ctx)
    params = {k: v for k, v in {"page_size": page_size, "cursor": cursor}.items() if v is not None}
    with ctx_obj.client() as client:
        data = client.get(f"{_record_path(name, target_kind, target_name, kind, key)}/writes", params=params or None)
    emit_records(
        ctx_obj, data, route=("GET", "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}/writes")
    )


@app.command("consumers")
@covers(("GET", "/api/states/{name}/consumers"))
def state_consumers(ctx: typer.Context, name: Annotated[str, typer.Argument(help="The state name.")]) -> None:
    """List every holder of a state.

    Consumers whose records you may not open are counted per kind, not named.
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/states/{seg(name)}/consumers")
    emit_records(ctx_obj, data, route=("GET", "/api/states/{name}/consumers"))


@app.command("prune")
@covers(("POST", "/api/state-retention/prune"))
def prune_state_retention(ctx: typer.Context) -> None:
    """Prune every record past its state's retention horizon."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post("/api/state-retention/prune"))


# -- pending saves ------------------------------------------------------------
# ``tai states pending-saves`` — the saves a run wrote durably before its reply and that
# apply after it. A failed one holds its subjects until it is retried (after its cause is
# repaired) or discarded.
pending_saves_app = typer.Typer(
    name="pending-saves", help="List, retry or discard pending state saves.", no_args_is_help=True
)
app.add_typer(pending_saves_app)


@pending_saves_app.command("list")
@covers(("GET", "/api/state-pending-saves"))
def list_state_pending_saves(
    ctx: typer.Context,
    status: Annotated[
        str | None,
        typer.Option(
            "--status",
            help="'outstanding' (every save), 'failed' (the failed ones), 'awaiting_outcome' "
            "(writes held until a reply's outcome) or 'parked' (writes a parked turn held until the "
            "resumed turn's reply).",
        ),
    ] = None,
    page_size: Annotated[int | None, typer.Option("--page-size", help="Rows per page.")] = None,
    cursor: PageCursor = None,
) -> None:
    """List the outstanding pending state saves, newest first."""
    ctx_obj = app_context(ctx)
    params = {k: v for k, v in {"status": status, "page_size": page_size, "cursor": cursor}.items() if v is not None}
    with ctx_obj.client() as client:
        data = client.get("/api/state-pending-saves", params=params or None)
    emit_records(ctx_obj, data, route=("GET", "/api/state-pending-saves"))


@pending_saves_app.command("retry")
@covers(("POST", "/api/state-pending-saves/{id}/retry"))
def retry_state_pending_save(
    ctx: typer.Context, save_id: Annotated[str, typer.Argument(metavar="ID", help="The failed pending save's id.")]
) -> None:
    """Retry a failed pending save: requeue it and apply its records now."""
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.post(f"/api/state-pending-saves/{seg(save_id)}/retry"))


@pending_saves_app.command("discard")
@covers(("DELETE", "/api/state-pending-saves/{id}"))
def discard_state_pending_save(
    ctx: typer.Context,
    save_id: Annotated[str, typer.Argument(metavar="ID", help="The failed pending save's, or held writes', id.")],
    yes: Annotated[
        bool, typer.Option("--yes", help="Confirm: what it has not applied is dropped, records already applied stay.")
    ] = False,
) -> None:
    """Discard a failed pending save, releasing its subjects, or writes held for a reply's outcome, for good."""
    if not yes:
        raise typer.BadParameter("pass --yes to discard a pending save")
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        emit_result(ctx_obj, client.delete(f"/api/state-pending-saves/{seg(save_id)}"))
