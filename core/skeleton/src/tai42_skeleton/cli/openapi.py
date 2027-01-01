"""The OpenAPI 3.1 emitter — turns the route-metadata registry into a spec.

The app is a FastMCP + Starlette ``custom_route`` server, so it emits no schema
of its own. This module walks the shared route-enumeration primitive
(:func:`tai42_skeleton.app.route_registry.scan.load_api_routes`) and builds a valid
OpenAPI 3.1 document: one operation per method, api-key ``security`` for authed
routes, request bodies and query parameters described in pydantic's VALIDATION
mode (what a client may SEND), responses described in pydantic's SERIALIZATION
mode (what the server EMITS — a ``@computed_field`` and a field the server always
writes are present and required), and responses that wrap the ``{"data": ...}``
success envelope and the ``{"error": ...}`` failure envelope.

The two modes are generated together in a single :func:`pydantic.json_schema.models_json_schema`
pass over every ``(model, mode)`` pair the routes reference. A model that appears in
both roles with schemas that differ between the modes is split into pydantic's
``-Input`` / ``-Output`` components automatically, and each ``$ref`` resolves to the
component for its role; a model used in one mode keeps its bare name.

The sources of a ``503`` are kept apart, because they answer with different bodies
or mean different things. A route's ``error_statuses`` are the statuses it answers
with the plain ``{"error": ...}`` envelope, so a declared ``503`` (an operation's
``UnavailableError``) documents that envelope as a retriable refusal. The others are
declared by flags: the reload gate (``reload_gated``) answers the constant-message
``ReloadingError`` body plus the ``Retry-After`` header, and the leaving refusal
(``answers_leaving``) answers the ``LeavingError`` body naming why the worker
leaves, both retriable; a landed change's owed completion (``answers_completion_owed``)
answers the ``CompletionOwedError`` body marked ``completion_owed``, described as
landed, not retriable. This module owns the three shapes. A route carrying several
publishes one ``503`` admitting each of its bodies and naming each meaning.

Emission is OFFLINE by construction: the registry is populated purely by
importing the router modules, so no database, Redis, or live config/manifest is
required. The docs pipeline emits the spec with no environment booted, so
emission must never need one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from importlib.metadata import version
from typing import Any

from pydantic import BaseModel
from pydantic.json_schema import JsonSchemaMode, models_json_schema
from tai42_contract.access_control import API_KEY_HEADER

from tai42_skeleton.app.reload_gate import REJECT_MESSAGE
from tai42_skeleton.app.route_registry.metadata import RouteMetadata
from tai42_skeleton.app.route_registry.route_action import method_to_action
from tai42_skeleton.app.route_registry.scan import load_api_routes

_SECURITY_SCHEME = "ApiKeyAuth"

# The literal prefix of every component ``$ref`` target the document carries.
_REF_PREFIX = "#/components/schemas/"

# The pydantic ``$ref`` target for every generated component schema.
_REF_TEMPLATE = _REF_PREFIX + "{model}"

# A request body or query parameter describes what a client may SEND; a response
# describes what the server EMITS.
_VALIDATION: JsonSchemaMode = "validation"
_SERIALIZATION: JsonSchemaMode = "serialization"

# Shared response-envelope component schemas.
_ERROR_SCHEMA = "Error"
_RELOADING_ERROR_SCHEMA = "ReloadingError"
_LEAVING_ERROR_SCHEMA = "LeavingError"
_COMPLETION_OWED_ERROR_SCHEMA = "CompletionOwedError"

_PATH_PARAM = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")

# The path-parameter extension naming a Starlette converter the spec template drops.
_CONVERTER_EXTENSION = "x-tai42-converter"

_NON_JSON_DESCRIPTIONS: dict[str, str] = {
    "text/event-stream": "Server-sent event stream.",
    "text/csv": "CSV export.",
    "application/octet-stream": "Asset bytes.",
    "text/html": "HTML page.",
}

_STATUS_DESCRIPTIONS: dict[int, str] = {
    400: "Malformed request.",
    401: "Missing or invalid api key.",
    403: "Forbidden.",
    404: "Resource not found.",
    409: "Conflict with the current resource state.",
    410: "Resource no longer available.",
    413: "Request body too large.",
    415: "Unsupported media type.",
    422: "Request failed validation.",
    500: "Internal server error.",
}

# What each retriable ``503`` body says happened, in the order a route's one ``503`` slot lists
# its bodies; the slot's description names the reason of each body it admits.
_UNAVAILABLE_REASON = "the server cannot serve this request right now"
_RELOADING_REASON = "the server is applying a config reload"
_LEAVING_REASON = "this worker is leaving and begins no change"
# The owed completion's ``503`` follows a change that landed, so it is no transient refusal.
_COMPLETION_OWED_DESCRIPTION = (
    'Marked "completion_owed", the answer is no refusal: a change the request made landed, and the '
    "error names it and what is not done."
)


def _openapi_path(path: str) -> str:
    """Rewrite Starlette path params to OpenAPI form, dropping the ``:path`` converter suffix.

    ``/x/{p:path}`` -> ``/x/{p}``.
    """
    return _PATH_PARAM.sub(lambda m: "{" + m.group(1) + "}", path)


def _path_parameters(path: str) -> list[dict[str, Any]]:
    """One required string parameter per path placeholder.

    A placeholder with Starlette's ``path`` converter matches across ``/`` separators; the
    spec template drops the converter, so the parameter carries it as ``x-tai42-converter``
    for a client building the path.
    """
    parameters: list[dict[str, Any]] = []
    for match in _PATH_PARAM.finditer(path):
        parameter: dict[str, Any] = {
            "name": match.group(1),
            "in": "path",
            "required": True,
            "schema": {"type": "string"},
        }
        if match.group(2) == "path":
            parameter[_CONVERTER_EXTENSION] = "path"
        parameters.append(parameter)
    return parameters


def _operation_id(method: str, path: str) -> str:
    slug = _PATH_PARAM.sub(lambda m: m.group(1), path)
    slug = re.sub(r"[^0-9a-zA-Z]+", "_", slug).strip("_")
    return f"{method.lower()}_{slug}"


# Envelope schema names the emitter reserves for the shared error responses; a
# request/response model may never claim one.
_RESERVED_SCHEMA_NAMES = frozenset(
    {_ERROR_SCHEMA, _RELOADING_ERROR_SCHEMA, _LEAVING_ERROR_SCHEMA, _COMPLETION_OWED_ERROR_SCHEMA}
)


def _assign_component(components: dict[str, Any], name: str, schema: dict[str, Any]) -> None:
    """Write ``schema`` under ``name`` in ``components``, raising LOUDLY on a name collision.

    A silent keep or overwrite would otherwise land the wrong schema. The collision cases: a
    reserved envelope name, or two distinct models (or ``$defs``) sharing a ``__name__`` with
    differing schemas. Re-registering an identical schema (the same model reached twice) is a no-op.
    """
    if name in _RESERVED_SCHEMA_NAMES:
        raise ValueError(f"schema name {name!r} collides with a reserved response-envelope component")
    existing = components.get(name)
    if existing is not None and existing != schema:
        raise ValueError(f"schema name {name!r} maps to two distinct schemas — a component-name collision")
    components[name] = schema


class _ComponentSchemas:
    """The role-correct component ``$ref`` for a model, from one shared generation.

    Built by :func:`_component_schemas` from every ``(model, mode)`` pair the routes
    reference through a single :func:`models_json_schema` call. ``ref`` returns
    the ``{"$ref": ...}`` for a model in a given mode — pointing at its ``-Input`` /
    ``-Output`` component when the two modes differ, or its bare name when they do not.
    ``validation_schema`` returns a model's validation-mode definition, from which the
    query-parameter builder reads properties and required flags.
    """

    def __init__(
        self,
        refs: Mapping[tuple[Any, JsonSchemaMode], dict[str, Any]],
        definitions: dict[str, dict[str, Any]],
    ) -> None:
        self._refs = dict(refs)
        self._definitions = definitions

    def ref(self, model: type[BaseModel], mode: JsonSchemaMode) -> dict[str, Any]:
        return dict(self._refs[(model, mode)])

    def validation_schema(self, model: type[BaseModel]) -> dict[str, Any]:
        name = self._refs[(model, _VALIDATION)]["$ref"].rsplit("/", 1)[-1]
        return self._definitions[name]


def _request_models(meta: RouteMetadata) -> dict[str, type[BaseModel]]:
    """The model of each request the route reads, by its media type; a read method reads the JSON one as its query."""
    json_model = {} if meta.request_model is None else {"application/json": meta.request_model}
    return {**json_model, **meta.request_models_by_media_type}


def _route_model_modes(
    metas: Iterable[RouteMetadata],
) -> set[tuple[type[BaseModel], JsonSchemaMode]]:
    """Every ``(model, mode)`` pair the routes reference.

    A request body and a query model describe what a client SENDS, so they are collected
    in VALIDATION mode; a response model describes what the server EMITS, so it is
    collected in SERIALIZATION mode.
    """
    pairs: set[tuple[type[BaseModel], JsonSchemaMode]] = set()
    for meta in metas:
        if meta.response_model is not None:
            pairs.add((meta.response_model, _SERIALIZATION))
        pairs.update((model, _SERIALIZATION) for model in meta.error_models.values())
        pairs.update((model, _VALIDATION) for model in _request_models(meta).values())
        if meta.query_model is not None:
            pairs.add((meta.query_model, _VALIDATION))
    return pairs


def _component_schemas(
    pairs: Iterable[tuple[type[BaseModel], JsonSchemaMode]], components: dict[str, Any]
) -> _ComponentSchemas:
    """Generate the given ``(model, mode)`` component schemas in one pass and merge them.

    The pairs are sorted by ``(qualname, mode)`` for byte-stable output, then produced
    through a single :func:`models_json_schema` call so a model used in both modes gets
    pydantic's ``-Input`` / ``-Output`` split and every ``$ref`` resolves. Each definition is
    merged into ``components`` through :func:`_assign_component`, so a model that claims a
    reserved envelope name still raises LOUDLY.
    """
    ordered = sorted(set(pairs), key=lambda pair: (pair[0].__qualname__, pair[1]))
    mapping, definitions = models_json_schema(ordered, ref_template=_REF_TEMPLATE)
    defs = definitions.get("$defs", {})
    for name, schema in defs.items():
        _assign_component(components, name, schema)
    return _ComponentSchemas(mapping, defs)


_NULL_BRANCH = {"type": "null"}


def _query_schema(prop_schema: dict[str, Any]) -> dict[str, Any]:
    """A field's JSON schema as a QUERY parameter's schema, with nullability stripped.

    A query string carries no JSON ``null``: a client omits a parameter, it never sends one
    valued null. So pydantic's rendering of ``T | None`` — ``anyOf [T, null]`` plus
    ``default: null`` — is collapsed to plain ``T`` with no default, and a union of several
    real branches keeps its ``anyOf`` minus the null branch. Sibling keywords (``title``,
    ``description``, bounds) survive the collapse. A non-nullable schema passes through.
    """
    schema = dict(prop_schema)
    branches = schema.get("anyOf")
    if isinstance(branches, list) and _NULL_BRANCH in branches:
        real = [branch for branch in branches if branch != _NULL_BRANCH]
        del schema["anyOf"]
        if len(real) == 1:
            schema = {**real[0], **schema}
        else:
            schema["anyOf"] = real
    if "default" in schema and schema["default"] is None:
        del schema["default"]
    return schema


def _query_parameters(model: type[BaseModel], schemas: _ComponentSchemas) -> list[dict[str, Any]]:
    """A model's fields as ``in: query`` parameters — a read method's ``request_model``, or any ``query_model``.

    A model whose fields are query inputs (a GET reading its inputs from the query string,
    or a door declaring a ``query_model``) turns each field into a query parameter, never a
    request body. Each parameter carries the field's own JSON schema — a ``list[…]`` field
    keeps its ``array`` schema, published as a repeated ``?name=`` param under OpenAPI's
    default form serialization — stripped of nullability by :func:`_query_schema`, and is
    ``required`` exactly when the model marks it required (a field with a default is
    optional). The field's description rides on the PARAMETER, not on its schema: it is the
    Parameter Object's own ``description`` that a generator renders, so it is moved there
    rather than left where only a schema-aware reader would find it. The model's
    validation-mode schema is read from the shared definitions, so any ``$defs`` a field
    schema references are already merged into ``components`` and the ``$ref``s resolve.
    """
    schema = schemas.validation_schema(model)
    required = set(schema.get("required", []))
    parameters: list[dict[str, Any]] = []
    for name, prop_schema in schema.get("properties", {}).items():
        param_schema = _query_schema(prop_schema)
        parameter: dict[str, Any] = {"name": name, "in": "query"}
        description = param_schema.pop("description", None)
        if description is not None:
            parameter["description"] = description
        parameter["required"] = name in required
        parameter["schema"] = param_schema
        parameters.append(parameter)
    return parameters


def _check_unique_parameters(parameters: list[dict[str, Any]], *, path: str, method: str) -> None:
    """Refuse a route whose assembled parameters repeat a ``(name, in)`` pair.

    OpenAPI forbids the duplicate, and the sources can collide unseen: a path param named
    like a model field, a read door's ``request_model`` overlapping its ``query_model``, or
    two fields aliased to one query key. Emitting it would ship an invalid document, so it
    fails the emission LOUDLY naming the route and the parameter.
    """
    seen: set[tuple[str, str]] = set()
    for parameter in parameters:
        key = (parameter["name"], parameter["in"])
        if key in seen:
            raise ValueError(
                f"{method} {path} declares parameter {key[0]!r} in {key[1]} twice — "
                "the path, the request_model, and the query_model must not claim the same name"
            )
        seen.add(key)


def _json_envelope_schema(model: type[BaseModel] | None, schemas: _ComponentSchemas) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"data": {} if model is None else schemas.ref(model, _SERIALIZATION)},
        "required": ["data"],
    }


def _json_body_schema(meta: RouteMetadata, model: type[BaseModel] | None, schemas: _ComponentSchemas) -> dict[str, Any]:
    """The ``application/json`` schema of a body of the route that is ``model``'s, a success or a typed refusal.

    An enveloped route (the default) wraps its model in ``{"data": <model>}``. A route
    declared ``enveloped=False`` answers a RAW top-level body, so its model is the body
    schema DIRECTLY — a ``$ref`` with no ``data`` wrapper. An unwrapped route always
    carries a ``response_model`` (the registration guard enforces it); a missing one
    here is a broken registration, raised LOUDLY rather than emitting an empty body.
    """
    if meta.enveloped:
        return _json_envelope_schema(model, schemas)
    if model is None:
        raise ValueError(f"route {meta.path} declares enveloped=False without a response_model")
    return schemas.ref(model, _SERIALIZATION)


def _success_response(meta: RouteMetadata, method: str, schemas: _ComponentSchemas) -> dict[str, Any]:
    """The 200/2xx response for ``method``, documenting every content type it serves.

    ``application/json`` carries the ``{"data": ...}`` envelope by default, or the
    model's schema DIRECTLY when the route is declared ``enveloped=False`` (a raw
    top-level body); a streaming, CSV, HTML, or asset/download type answers its own
    media type instead. A method that serves more than one type (the runs export: CSV
    or a JSON download) lists them all under ``content``.

    A route with no typed body carries a ``response_model`` of ``None`` and a
    ``no_body_reason`` (the registration guard enforces the pairing): the reason
    becomes the response ``description`` and rides an ``x-no-body`` extension, so the
    absence of a ``{"data": <model>}`` schema is a declared, described exception
    rather than a silent empty ``data``.
    """
    media_types = meta.success_media_types[method]
    content: dict[str, Any] = {}
    for media_type in media_types:
        if media_type == "application/json":
            content[media_type] = {"schema": _json_body_schema(meta, meta.response_model, schemas)}
        else:
            content[media_type] = {"schema": {"type": "string"}}
    no_body_reason = meta.response_model is None and meta.no_body_reason
    if no_body_reason:
        description = no_body_reason
    elif len(media_types) == 1 and media_types[0] != "application/json":
        description = _NON_JSON_DESCRIPTIONS.get(media_types[0], "Success.")
    else:
        description = "Success."
    response: dict[str, Any] = {"description": description, "content": content}
    if no_body_reason:
        response["x-no-body"] = no_body_reason
    return response


def _error_response(status: int) -> dict[str, Any]:
    """The response for a status the route answers with the plain ``{"error": ...}`` envelope.

    Covers every entry of ``error_statuses`` but ``503``, which ``_unavailable_response`` publishes.
    """
    return {
        "description": _STATUS_DESCRIPTIONS.get(status, "Error."),
        "content": {"application/json": {"schema": {"$ref": f"{_REF_PREFIX}{_ERROR_SCHEMA}"}}},
    }


def _unavailable_response(meta: RouteMetadata) -> dict[str, Any] | None:
    """The route's one ``503`` slot, admitting the body of every source of a ``503`` it carries.

    The retriable sources: a declared ``503`` (``503`` in ``error_statuses``) answers the plain
    ``Error`` envelope; the reload gate (``reload_gated``) the constant-message ``ReloadingError``
    body plus the ``Retry-After`` header it stamps; the leaving refusal (``answers_leaving``) the
    ``LeavingError`` body. A landed change's owed completion (``answers_completion_owed``) answers
    the ``CompletionOwedError`` body and is described apart, since its change landed. One shape
    publishes its body's ``$ref``; several publish ``anyOf`` — not ``oneOf``: ``Error`` is open (it
    constrains only ``error``), so each other body satisfies two branches, and under
    ``oneOf``, which demands exactly one match, the route's own answer would fail its own spec.
    ``None`` for a route with no source.
    """
    shapes = [
        shape
        for shape, present in (
            (_ERROR_SCHEMA, 503 in meta.error_statuses),
            (_RELOADING_ERROR_SCHEMA, meta.reload_gated),
            (_LEAVING_ERROR_SCHEMA, meta.answers_leaving),
            (_COMPLETION_OWED_ERROR_SCHEMA, meta.answers_completion_owed),
        )
        if present
    ]
    if not shapes:
        return None
    reasons = ", or ".join(
        reason
        for reason, present in (
            (_UNAVAILABLE_REASON, 503 in meta.error_statuses),
            (_RELOADING_REASON, meta.reload_gated),
            (_LEAVING_REASON, meta.answers_leaving),
        )
        if present
    )
    descriptions = [f"{reasons[0].upper()}{reasons[1:]}; retry shortly."] if reasons else []
    if meta.answers_completion_owed:
        descriptions.append(_COMPLETION_OWED_DESCRIPTION)
    refs: list[dict[str, Any]] = [{"$ref": f"{_REF_PREFIX}{shape}"} for shape in shapes]
    response: dict[str, Any] = {
        "description": " ".join(descriptions),
        "content": {"application/json": {"schema": refs[0] if len(refs) == 1 else {"anyOf": refs}}},
    }
    if meta.reload_gated:
        header_description = "Seconds to wait before retrying."
        if len(refs) > 1:
            header_description = "Seconds to wait before retrying; carried by the reloading answer."
        response["headers"] = {"Retry-After": {"description": header_description, "schema": {"type": "integer"}}}
    return response


def _operation_responses(meta: RouteMetadata, method: str, schemas: _ComponentSchemas) -> dict[str, Any]:
    """The operation's ``responses`` map.

    Covers the success status, any additional success statuses, the refusals answered with a model
    of their own, the plain-envelope error statuses other than ``503``, and the one ``503`` slot
    admitting every ``503`` body the route answers.
    """
    responses: dict[str, Any] = {str(meta.success_status): _success_response(meta, method, schemas)}
    for status in meta.additional_success_statuses:
        responses[str(status)] = _success_response(meta, method, schemas)
    for status, model in meta.error_models.items():
        responses[str(status)] = {
            "description": _STATUS_DESCRIPTIONS.get(status, "Error."),
            "content": {"application/json": {"schema": _json_body_schema(meta, model, schemas)}},
        }
    for status in meta.error_statuses:
        if status != 503:
            responses[str(status)] = _error_response(status)
    unavailable = _unavailable_response(meta)
    if unavailable is not None:
        responses["503"] = unavailable
    return responses


def _operation_parameters(meta: RouteMetadata, method: str, schemas: _ComponentSchemas) -> list[dict[str, Any]]:
    """The operation's parameters.

    Path params, then a read method's ``request_model`` fields as ``in: query`` (a GET reads its
    inputs from the query string, never a body), then any ``query_model`` fields (``in: query`` for
    ANY method). Refuses a duplicate ``(name, in)`` pair before returning.
    """
    parameters = _path_parameters(meta.path)
    if meta.request_model is not None and method_to_action(method) == "read":
        parameters = parameters + _query_parameters(meta.request_model, schemas)
    if meta.query_model is not None:
        parameters = parameters + _query_parameters(meta.query_model, schemas)
    if parameters:
        _check_unique_parameters(parameters, path=meta.path, method=method)
    return parameters


def _operation(meta: RouteMetadata, method: str, schemas: _ComponentSchemas) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "operationId": _operation_id(method, meta.path),
        "summary": meta.summary,
        "tags": list(meta.tags),
        "responses": _operation_responses(meta, method, schemas),
    }
    if meta.description:
        operation["description"] = meta.description

    parameters = _operation_parameters(meta, method, schemas)
    if parameters:
        operation["parameters"] = parameters

    # A body-reading (write) method takes a ``requestBody`` with the model of each media type the
    # route reads, in validation mode; a read method documents its ``request_model`` as query
    # params instead.
    request_models = _request_models(meta)
    if request_models and method_to_action(method) == "write":
        operation["requestBody"] = {
            "required": True,
            "content": {
                media_type: {"schema": schemas.ref(model, _VALIDATION)} for media_type, model in request_models.items()
            },
        }

    if meta.authed:
        operation["security"] = [{_SECURITY_SCHEME: []}]

    # A destructive route advertises it so a client can gate the call.
    if meta.destructive:
        operation["x-destructive"] = True

    return operation


def _ref_targets(node: Any) -> Iterator[str]:
    """Every component name a ``#/components/schemas/<name>`` reference inside ``node`` points at.

    Walks nested mappings and lists, yielding the bare name after the prefix. Two forms carry
    such a reference in OpenAPI 3.1: a ``$ref`` string, and each value of a
    ``discriminator.mapping`` object (a mapping value may also be a bare schema name, which
    is not a ``#/components/schemas/`` reference and is skipped). A reference to anything else
    (a header, an external target) is skipped.
    """
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and value.startswith(_REF_PREFIX):
                yield value[len(_REF_PREFIX) :]
            elif key == "discriminator" and isinstance(value, Mapping):
                mapping = value.get("mapping")
                if isinstance(mapping, Mapping):
                    for target in mapping.values():
                        if isinstance(target, str) and target.startswith(_REF_PREFIX):
                            yield target[len(_REF_PREFIX) :]
                yield from _ref_targets(value)
            else:
                yield from _ref_targets(value)
    elif isinstance(node, list):
        for item in node:
            yield from _ref_targets(item)


def _referenced_components(paths: Mapping[str, Any], components: Mapping[str, Any]) -> set[str]:
    """The component names the document actually uses.

    Seeds from every ``$ref`` in ``paths`` plus the reserved response-envelope names the
    emitter builds and references itself, then follows ``$ref``s transitively through the
    definitions in ``components`` so a nested schema a kept schema references stays too. The
    walk drains its frontier in sorted order for a deterministic traversal; the result is a
    set, so it is order-independent regardless.

    A query model is inlined as parameters by :func:`_query_parameters` and its own top-level
    schema is never ``$ref``'d, so it falls out of this set — unless something else references
    it, in which case it legitimately stays.
    """
    reachable: set[str] = set()
    frontier = sorted(set(_ref_targets(paths)) | _RESERVED_SCHEMA_NAMES)
    while frontier:
        name = frontier.pop()
        if name in reachable:
            continue
        reachable.add(name)
        schema = components.get(name)
        if schema is None:
            continue
        frontier.extend(sorted(target for target in _ref_targets(schema) if target not in reachable))
    return reachable


def build_openapi_spec() -> dict[str, Any]:
    """Build the OpenAPI 3.1 document for the ``/api/*`` surface.

    Offline: reads the route-metadata registry only. Every registered ``/api/*``
    route appears; reload-gated routes carry the retriable ``503`` response.
    """
    components: dict[str, Any] = {
        _ERROR_SCHEMA: {
            "type": "object",
            "properties": {
                "error": {"type": "string"},
                # ``code`` is the machine-readable reason a raiser opts into via
                # ``extra={"code": …}`` (e.g. the 501 not-configured family), merged into
                # the body beside ``error`` by the route adapter. Optional — absent from
                # ``required`` — so an error carrying only ``error`` still validates.
                "code": {
                    "type": "string",
                    "description": (
                        "Stable machine-readable reason a client keys a dedicated error state on, "
                        "present on refusals that opt in (e.g. a 501 not-configured refusal). "
                        "Optional: absent when the error carries only a human-readable message."
                    ),
                },
                "field": {
                    "type": "string",
                    "description": "The request-body member a refusal is about, present on refusals that name one.",
                },
                "fields": {
                    "type": "array",
                    "description": (
                        "The members of the request — its body's, or its query's — a validation refusal names: "
                        "each one's location and the failure's type, never the value sent. Present on refusals "
                        "that name them."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "loc": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                            "type": {"type": "string"},
                        },
                        "required": ["loc", "type"],
                    },
                },
            },
            "required": ["error"],
        },
        _RELOADING_ERROR_SCHEMA: {
            "type": "object",
            "properties": {
                "error": {"type": "string", "const": REJECT_MESSAGE},
                "reloading": {"type": "boolean", "const": True},
            },
            "required": ["error", "reloading"],
        },
        _LEAVING_ERROR_SCHEMA: {
            "type": "object",
            "properties": {
                "error": {"type": "string"},
                "leaving": {
                    "type": "string",
                    "description": "Why the worker is leaving; the caller retries on a worker that is not leaving.",
                },
            },
            "required": ["error", "leaving"],
        },
        _COMPLETION_OWED_ERROR_SCHEMA: {
            "type": "object",
            "properties": {
                "error": {"type": "string"},
                "completion_owed": {
                    "type": "boolean",
                    "const": True,
                    "description": "A change the request made landed; the error names it and what is not done.",
                },
            },
            "required": ["error", "completion_owed"],
        },
    }

    metas = list(load_api_routes())
    schemas = _component_schemas(_route_model_modes(metas), components)

    paths: dict[str, dict[str, Any]] = {}
    for meta in metas:
        oapath = paths.setdefault(_openapi_path(meta.path), {})
        for method in meta.methods:
            oapath[method.lower()] = _operation(meta, method, schemas)

    # Publish only the components the document references. Every ``(model, mode)`` pair was
    # generated so ``schemas`` can resolve a query model's validation schema for
    # :func:`_query_parameters`, but a query model is inlined as parameters and never
    # ``$ref``'d, so its own top-level definition must not leak into the spec. Prune to the
    # set reachable from ``paths`` (plus the reserved envelopes); the resolver keeps every
    # definition internally, untouched.
    reachable = _referenced_components(paths, components)
    published = {name: schema for name, schema in components.items() if name in reachable}

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "tai42-skeleton API",
            "version": version("tai42-skeleton"),
            "description": (
                "The operator HTTP surface served under /api/*. "
                "The platform's core routes. Plugin routes are published by each plugin."
            ),
        },
        "paths": paths,
        "components": {
            "schemas": published,
            "securitySchemes": {_SECURITY_SCHEME: {"type": "apiKey", "in": "header", "name": API_KEY_HEADER}},
        },
    }


def openapi_json(spec: dict[str, Any]) -> str:
    """The canonical on-disk form of a spec — sorted keys, two-space indent, non-ASCII un-escaped, trailing newline.

    The form is a pure function of the spec, so a release, which emits the artifact again at its new
    version, touches only the ``info.version`` line.
    """
    return json.dumps(spec, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def openapi_drift(fresh: dict[str, Any], committed: dict[str, Any]) -> list[str]:
    """The distinct reasons the committed artifact is stale against a fresh build, or empty when it is fresh.

    ``info.version`` is the running package version, a SEPARATE equality, so a version-only bump is
    reported as the version line and never as shape drift. The shape is compared with
    ``info.version`` removed from both copies: each path and each component schema by name, and
    any other difference (``openapi``, the rest of ``info``, the security schemes) as the envelope.
    """
    lines: list[str] = []
    fresh_version = fresh.get("info", {}).get("version")
    committed_version = committed.get("info", {}).get("version")
    if committed_version != fresh_version:
        lines.append(
            f"info.version {committed_version!r} in the committed artifact does not match the running "
            f"package version {fresh_version!r}"
        )
    lines.extend(_named_drift("path", fresh.get("paths", {}), committed.get("paths", {})))
    fresh_components = fresh.get("components", {})
    committed_components = committed.get("components", {})
    lines.extend(
        _named_drift("component", fresh_components.get("schemas", {}), committed_components.get("schemas", {}))
    )
    if _envelope(fresh) != _envelope(committed):
        lines.append("the spec envelope changed")
    return lines


def _named_drift(kind: str, fresh: Mapping[str, Any], committed: Mapping[str, Any]) -> Iterator[str]:
    """One line per name new in ``fresh``, removed from it, or reshaped, in name order."""
    for name in sorted(set(fresh) | set(committed)):
        if name not in committed:
            yield f"{kind} {name!r} is new"
        elif name not in fresh:
            yield f"{kind} {name!r} was removed"
        elif fresh[name] != committed[name]:
            yield f"{kind} {name!r} changed shape"


def _envelope(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The spec without its paths, its component schemas and ``info.version``."""
    envelope = {key: value for key, value in spec.items() if key != "paths"}
    envelope["info"] = {key: value for key, value in spec.get("info", {}).items() if key != "version"}
    envelope["components"] = {key: value for key, value in spec.get("components", {}).items() if key != "schemas"}
    return envelope
