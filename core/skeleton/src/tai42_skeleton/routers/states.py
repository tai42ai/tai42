"""HTTP routes for the subject-keyed state store (all AUTHED).

Covers ``/api/states*``, the siblings ``/api/state-templates*`` and ``/api/state-pending-saves*``,
and ``/api/state-retention/prune``.
Thin adapters over the operations in :mod:`tai42_skeleton.operations.states` (the template collection's in
:mod:`tai42_skeleton.operations.state_templates`, the shares in :mod:`tai42_skeleton.operations.state_shares`); a
door whose body is no plain model is parsed at the HTTP edge into the operation's flat kwargs. The sibling
``/api/state-templates`` collection keeps the templates OFF the ``/api/states/{name}``
position, so a state literally named ``templates`` stays reachable at ``GET
/api/states/templates`` while ``GET /api/state-templates`` lists templates; the
literal-prefix sibling + retention routes register BEFORE the ``/api/states`` template
routes so the most-specific match is unambiguous. A state template is uploaded and read back as
``{"document": {...}, "jq": "<its jq file>"}``: ``jq`` is optional on upload and ``null`` on read when the
template has none.

Success bodies are ``{"data": ...}``; failures are ``{"error": "<message>"}`` (the states
OFF refusal also carries a stable ``code``).
"""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import (
    JSON_PARSE_ERRORS,
    read_body_int,
    read_json_object,
    read_optional_json_object,
    register_operation_route,
)
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.response_models.states import (
    StateApplyRequest,
    StateAttachmentUpdateRequest,
    StateFoldRequest,
    StateRecordDocument,
    StateRecordPatch,
    StateSearchRequest,
    StateTemplateJqApplyRequest,
    StateValidateRequest,
)
from tai42_skeleton.operations.state_shares import (
    share_state as _share_state_op,
)
from tai42_skeleton.operations.state_shares import (
    share_state_template as _share_state_template_op,
)
from tai42_skeleton.operations.state_shares import (
    unshare_state as _unshare_state_op,
)
from tai42_skeleton.operations.state_shares import (
    unshare_state_template as _unshare_state_template_op,
)
from tai42_skeleton.operations.state_templates import (
    delete_state_template as _delete_state_template_op,
)
from tai42_skeleton.operations.state_templates import (
    get_state_template as _get_state_template_op,
)
from tai42_skeleton.operations.state_templates import (
    list_state_templates as _list_state_templates_op,
)
from tai42_skeleton.operations.state_templates import (
    put_state_template as _put_state_template_op,
)
from tai42_skeleton.operations.states import (
    apply_state_record as _apply_state_record_op,
)
from tai42_skeleton.operations.states import (
    apply_state_template_jq as _apply_state_template_jq_op,
)
from tai42_skeleton.operations.states import (
    attach_state_template as _attach_state_template_op,
)
from tai42_skeleton.operations.states import (
    check_state_attach as _check_state_attach_op,
)
from tai42_skeleton.operations.states import (
    check_state_records as _check_state_records_op,
)
from tai42_skeleton.operations.states import (
    delete_state as _delete_state_op,
)
from tai42_skeleton.operations.states import (
    detach_state_template as _detach_state_template_op,
)
from tai42_skeleton.operations.states import (
    erase_state_record as _erase_state_record_op,
)
from tai42_skeleton.operations.states import (
    eval_state_template_jq as _eval_state_template_jq_op,
)
from tai42_skeleton.operations.states import (
    fold_state_record as _fold_state_record_op,
)
from tai42_skeleton.operations.states import (
    get_state as _get_state_op,
)
from tai42_skeleton.operations.states import (
    get_state_attachment as _get_state_attachment_op,
)
from tai42_skeleton.operations.states import (
    list_state_attachments as _list_state_attachments_op,
)
from tai42_skeleton.operations.states import (
    list_state_migrations as _list_state_migrations_op,
)
from tai42_skeleton.operations.states import (
    list_state_subjects as _list_state_subjects_op,
)
from tai42_skeleton.operations.states import (
    list_state_writes as _list_state_writes_op,
)
from tai42_skeleton.operations.states import (
    list_states as _list_states_op,
)
from tai42_skeleton.operations.states import (
    merge_state_record as _merge_state_record_op,
)
from tai42_skeleton.operations.states import (
    prune_state_retention as _prune_state_retention_op,
)
from tai42_skeleton.operations.states import (
    put_state as _put_state_op,
)
from tai42_skeleton.operations.states import (
    read_state_record as _read_state_record_op,
)
from tai42_skeleton.operations.states import (
    replace_state_record as _replace_state_record_op,
)
from tai42_skeleton.operations.states import (
    search_state_records as _search_state_records_op,
)
from tai42_skeleton.operations.states import (
    state_consumers as _state_consumers_op,
)
from tai42_skeleton.operations.states import (
    state_stats as _state_stats_op,
)
from tai42_skeleton.operations.states import (
    state_template_referees as _state_template_referees_op,
)
from tai42_skeleton.operations.states import (
    update_state_attachment as _update_state_attachment_op,
)
from tai42_skeleton.operations.states import (
    validate_state_record as _validate_state_record_op,
)
from tai42_skeleton.operations.states_outbox import (
    discard_state_pending_save as _discard_state_pending_save_op,
)
from tai42_skeleton.operations.states_outbox import (
    list_state_pending_saves as _list_state_pending_saves_op,
)
from tai42_skeleton.operations.states_outbox import (
    retry_state_pending_save as _retry_state_pending_save_op,
)

#: The states family's door.
API_STATES_DOOR = DoorDeclaration(
    name="api:states",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="states",
    owner=__name__,
)
register_door(API_STATES_DOOR)

# -- request-edge readers -----------------------------------------------------


def _require_object(body: dict[str, Any], field: str) -> dict[str, Any]:
    value = body.get(field)
    if not isinstance(value, dict):
        raise BadRequestError(f"body must contain a JSON object {field!r}")
    return value


def _require_list(body: dict[str, Any], field: str) -> list[Any]:
    value = body.get(field)
    if not isinstance(value, list):
        raise BadRequestError(f"body must contain a JSON array {field!r}")
    return value


def _require_str(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value:
        raise BadRequestError(f"body must contain a non-empty string {field!r}")
    return value


def _query_bool(request: Request, field: str) -> bool:
    return request.query_params.get(field, "").lower() in {"1", "true", "yes"}


# -- HTTP-edge extractors -----------------------------------------------------


def _optional_migration(body: dict[str, Any]) -> dict[str, Any] | None:
    """The body's ``migration`` object, ``None`` when it carries none."""
    return None if body.get("migration") is None else _require_object(body, "migration")


def _refuse_unknown_fields(body: dict[str, Any], *known: str) -> None:
    """Refuse a body field the door does not take, naming it."""
    if unknown := sorted(set(body) - set(known)):
        raise BadRequestError(f"body has unknown field(s) {unknown}; it takes {', '.join(map(repr, known))}")


async def _extract_declaration(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    _refuse_unknown_fields(body, "declaration", "migration")
    return {"declaration": _require_object(body, "declaration"), "migration": _optional_migration(body)}


async def _extract_attach(request: Request) -> dict[str, Any]:
    return {"body": await read_json_object(request)}


async def _extract_detach(request: Request) -> dict[str, Any]:
    """The optional ``migration`` of a detach; a request with no body carries none."""
    body = await read_optional_json_object(request)
    if body is None:
        return {"migration": None}
    _refuse_unknown_fields(body, "migration")
    return {"migration": _optional_migration(body)}


async def _extract_attach_declarations(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    _refuse_unknown_fields(body, "declarations", "options")
    ctx: dict[str, Any] = {"declarations": _require_object(body, "declarations")}
    if "options" in body:
        ctx["options"] = _require_object(body, "options")
    return ctx


async def _extract_search(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    filters = body.get("filters", {})
    if not isinstance(filters, dict):
        raise BadRequestError("'filters' must be a JSON object")
    cursor = body.get("cursor")
    if cursor is not None and not isinstance(cursor, str):
        raise BadRequestError("'cursor' must be a string")
    ctx: dict[str, Any] = {"filters": filters, "cursor": cursor}
    page_size = read_body_int(body, "page_size")
    if page_size is not None:
        ctx["page_size"] = page_size
    return ctx


async def _extract_validate_body(request: Request) -> dict[str, Any]:
    """The whole request body AS the candidate document — any JSON value, object or not.

    A non-object document is NOT refused here: the operation answers a non-object body with a
    422 (the schema check's own verdict), so only an unparseable body is a 400 at the edge.
    """
    try:
        body = await request.json()
    except JSON_PARSE_ERRORS as exc:
        raise BadRequestError("invalid JSON body") from exc
    return {"data": body}


async def _extract_record_body(request: Request) -> dict[str, Any]:
    return {"data": await read_json_object(request)}


async def _extract_record_patch(request: Request) -> dict[str, Any]:
    return {"patch": await read_json_object(request)}


async def _extract_apply(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    op_id = body.get("op_id")
    if op_id is not None and not isinstance(op_id, str):
        raise BadRequestError("'op_id' must be a string")
    return {"ops": _require_list(body, "ops"), "op_id": op_id}


async def _extract_template_jq_params(request: Request) -> dict[str, Any]:
    """An input-purpose ``template_jq`` program's declared parameters from the query string.

    Each ``?<name>=<json>`` is decoded as a JSON value (so a param may be any JSON, not
    only a string). A value that is not valid JSON, one with a NaN or an infinity in it
    included, is a loud 400.
    """
    params: dict[str, Any] = {}
    for name, raw in request.query_params.items():
        try:
            params[name] = json.loads(raw)
            json.dumps(params[name], allow_nan=False)
        except JSON_PARSE_ERRORS as exc:
            raise BadRequestError(f"template_jq param {name!r} must be a JSON value: {exc}") from exc
    return {"params": params}


async def _extract_template_jq_body(request: Request) -> dict[str, Any]:
    """An update-purpose ``template_jq`` apply body ``{input?, op_id?}``.

    ``input`` (any JSON, the program's ``.input``, absent → null) and an optional string
    ``op_id`` idempotency key.
    """
    body = await read_json_object(request)
    op_id = body.get("op_id")
    if op_id is not None and not isinstance(op_id, str):
        raise BadRequestError("'op_id' must be a string")
    return {"input_": body.get("input"), "op_id": op_id}


async def _extract_fold(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    return {"into": _require_object(body, "into"), "mode": _require_str(body, "mode")}


async def _extract_template_install(request: Request) -> dict[str, Any]:
    body = await read_json_object(request)
    _refuse_unknown_fields(body, "document", "jq", "migration")
    jq = body.get("jq")
    if jq is not None and not isinstance(jq, str):
        raise BadRequestError("body field 'jq' must be a string or null")
    return {
        "document": _require_object(body, "document"),
        "jq": jq,
        "migration": _optional_migration(body),
        "replace": _query_bool(request, "replace"),
    }


# -- route registrations (literal siblings + retention FIRST) -----------------

# The single-record doors. ``{key}`` is one path segment addressed by its
# percent-encoded form: a subject key legitimately contains ``/`` (a thread key is
# ``bridge:{route}:{quote(principal)}/{external_user_id}``), so the caller encodes the
# slash as ``%2F``. ``use_raw_path_key`` below matches these doors on the raw path,
# keeping the key to one segment (and the ``…/writes`` sub-action unambiguous even for a
# key whose tail is ``writes``) before the key is decoded.
_RECORD_PATH = "/api/states/{name}/records/{target_kind}/{target_name}/{kind}/{key}"


list_state_templates = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_templates_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates",
    method="GET",
    action="read",
)
get_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates/{name}",
    method="GET",
    action="read",
)
put_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates/{name}",
    method="PUT",
    context_extractor=_extract_template_install,
    action="write",
)
delete_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates/{name}",
    method="DELETE",
    action="write",
)
share_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates/{name}/share",
    method="POST",
    action="write",
)
unshare_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/state-templates/{name}/unshare",
    method="POST",
    action="write",
)
list_state_pending_saves = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_pending_saves_op),
    door=API_STATES_DOOR.name,
    path="/api/state-pending-saves",
    method="GET",
    action="read",
)
retry_state_pending_save = register_operation_route(
    tai42_app,
    operation_metadata_of(_retry_state_pending_save_op),
    door=API_STATES_DOOR.name,
    path="/api/state-pending-saves/{id}/retry",
    method="POST",
    action="write",
)
discard_state_pending_save = register_operation_route(
    tai42_app,
    operation_metadata_of(_discard_state_pending_save_op),
    door=API_STATES_DOOR.name,
    path="/api/state-pending-saves/{id}",
    method="DELETE",
    action="write",
)
prune_state_retention = register_operation_route(
    tai42_app,
    operation_metadata_of(_prune_state_retention_op),
    door=API_STATES_DOOR.name,
    path="/api/state-retention/prune",
    method="POST",
    action="write",
)

list_states = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_states_op),
    door=API_STATES_DOOR.name,
    path="/api/states",
    method="GET",
    action="read",
)
get_state = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_state_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}",
    method="GET",
    action="read",
)
put_state = register_operation_route(
    tai42_app,
    operation_metadata_of(_put_state_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}",
    method="PUT",
    context_extractor=_extract_declaration,
    action="write",
)
delete_state = register_operation_route(
    tai42_app,
    operation_metadata_of(_delete_state_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}",
    method="DELETE",
    action="write",
)
share_state = register_operation_route(
    tai42_app,
    operation_metadata_of(_share_state_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/share",
    method="POST",
    action="write",
)
unshare_state = register_operation_route(
    tai42_app,
    operation_metadata_of(_unshare_state_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/unshare",
    method="POST",
    action="write",
)
state_stats = register_operation_route(
    tai42_app,
    operation_metadata_of(_state_stats_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/stats",
    method="GET",
    action="read",
)
list_state_migrations = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_migrations_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/migrations",
    method="GET",
    action="read",
)
list_state_attachments = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_attachments_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments",
    method="GET",
    action="read",
)
get_state_attachment = register_operation_route(
    tai42_app,
    operation_metadata_of(_get_state_attachment_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}",
    method="GET",
    action="read",
)
attach_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_attach_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}",
    method="PUT",
    context_extractor=_extract_attach,
    action="write",
)
# A POST, so its authz class is the write class, though it writes nothing.
check_state_attach = register_operation_route(
    tai42_app,
    operation_metadata_of(_check_state_attach_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}/check",
    method="POST",
    context_extractor=_extract_attach,
    action="write",
)
update_state_attachment = register_operation_route(
    tai42_app,
    operation_metadata_of(_update_state_attachment_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}",
    method="PATCH",
    context_extractor=_extract_attach_declarations,
    request_model=StateAttachmentUpdateRequest,
    action="write",
)
detach_state_template = register_operation_route(
    tai42_app,
    operation_metadata_of(_detach_state_template_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}",
    method="DELETE",
    context_extractor=_extract_detach,
    action="write",
)
state_template_referees = register_operation_route(
    tai42_app,
    operation_metadata_of(_state_template_referees_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/attachments/{template}/referees",
    method="GET",
    action="read",
)
list_state_subjects = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_subjects_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/subjects",
    method="GET",
    action="read",
)
search_state_records = register_operation_route(
    tai42_app,
    operation_metadata_of(_search_state_records_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/records/search",
    method="POST",
    context_extractor=_extract_search,
    request_model=StateSearchRequest,
    # A POST search reads records but its authz class follows its method (the platform
    # ties POST to the write class, as the preset dry-run door does) — never a POST=read.
    action="write",
)
# The record-validator doors sit beside ``search`` under ``/records`` — a literal segment
# each, registered BEFORE the ``_RECORD_PATH`` doors so the literal wins over the
# ``{target_kind}`` parameter. ``validate`` is a POST whose body IS the candidate document
# (its authz follows its method, the write class, as the ``search`` POST does); ``check`` is
# a GET reading the stored records against the schema.
validate_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_validate_state_record_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/records/validate",
    method="POST",
    context_extractor=_extract_validate_body,
    request_model=StateValidateRequest,
    action="write",
)
check_state_records = register_operation_route(
    tai42_app,
    operation_metadata_of(_check_state_records_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/records/check",
    method="GET",
    action="read",
)
read_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_read_state_record_op),
    door=API_STATES_DOOR.name,
    path=_RECORD_PATH,
    method="GET",
    action="read",
)
replace_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_replace_state_record_op),
    door=API_STATES_DOOR.name,
    path=_RECORD_PATH,
    method="PUT",
    context_extractor=_extract_record_body,
    request_model=StateRecordDocument,
    action="write",
)
merge_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_merge_state_record_op),
    door=API_STATES_DOOR.name,
    path=_RECORD_PATH,
    method="PATCH",
    context_extractor=_extract_record_patch,
    request_model=StateRecordPatch,
    action="write",
)
apply_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_apply_state_record_op),
    door=API_STATES_DOOR.name,
    path=f"{_RECORD_PATH}/deltas",
    method="POST",
    context_extractor=_extract_apply,
    request_model=StateApplyRequest,
    action="write",
)
erase_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_erase_state_record_op),
    door=API_STATES_DOOR.name,
    path=_RECORD_PATH,
    method="DELETE",
    action="write",
)
fold_state_record = register_operation_route(
    tai42_app,
    operation_metadata_of(_fold_state_record_op),
    door=API_STATES_DOOR.name,
    path=f"{_RECORD_PATH}/fold",
    method="POST",
    context_extractor=_extract_fold,
    request_model=StateFoldRequest,
    action="write",
)
list_state_writes = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_state_writes_op),
    door=API_STATES_DOOR.name,
    path=f"{_RECORD_PATH}/writes",
    method="GET",
    action="read",
)
# The template_jq sub-actions on a record. Registered BEFORE ``use_raw_path_key``
# below so the raw-path key covers them too (the ``{key}`` segment stays one segment even
# for a thread key carrying ``/``). The GET evaluates an input-purpose program (reads); the
# POST applies an update-purpose program, its authz following its method (the write class) —
# as the search POST does. Both share the ``…/template-jq/{program}`` path on their methods.
eval_state_template_jq = register_operation_route(
    tai42_app,
    operation_metadata_of(_eval_state_template_jq_op),
    door=API_STATES_DOOR.name,
    path=f"{_RECORD_PATH}/template-jq/{{program}}",
    method="GET",
    context_extractor=_extract_template_jq_params,
    action="read",
)
apply_state_template_jq = register_operation_route(
    tai42_app,
    operation_metadata_of(_apply_state_template_jq_op),
    door=API_STATES_DOOR.name,
    path=f"{_RECORD_PATH}/template-jq/{{program}}",
    method="POST",
    context_extractor=_extract_template_jq_body,
    request_model=StateTemplateJqApplyRequest,
    action="write",
)

# Match every single-record door against the raw request path so a percent-encoded ``/``
# in the ``{key}`` segment (a thread key carries ``/``) keeps the key to ONE segment — see
# ``_RECORD_PATH`` above. Applied AFTER registration, over the shared record-path prefix, so
# it covers the plain doors and the ``/deltas`` /``/fold`` /``/writes`` sub-actions at once.
tai42_app.http.use_raw_path_key(_RECORD_PATH)
state_consumers = register_operation_route(
    tai42_app,
    operation_metadata_of(_state_consumers_op),
    door=API_STATES_DOOR.name,
    path="/api/states/{name}/consumers",
    method="GET",
    action="read",
)
