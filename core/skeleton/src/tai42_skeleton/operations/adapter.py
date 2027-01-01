"""The route-adapter helper — turns an operation into a thin HTTP route.

An adapter route is declarative: this helper registers the HTTP surface over
:meth:`HttpSurface.custom_route`, and the generated handler parses/validates the
flat typed parameters, calls the operation, wraps the success payload in the
``{"data": ...}`` envelope, and maps the operation's declared errors to statuses.
Its reload gate is declared from the operation's metadata and enforced by the
route surface. It NEVER performs
authorization — that is a separate consumer (the HTTP middleware at the route
edge, the ``run_tool`` seam at the tool edge).
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Collection, Sequence
from collections.abc import Set as AbstractSet
from types import UnionType
from typing import TYPE_CHECKING, Any, Final, TypeGuard, Union, get_args, get_origin

from fastmcp.utilities.types import Audio, File, Image
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.datastructures import QueryParams
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Message
from tai42_contract.errors import CompletionOwedError, OperationError
from tai42_kit.db import DatabaseNotConfiguredError
from tai42_kit.model_refusals import refusals_text, validation_error_fields
from tai42_kit.settings import NotConfiguredError

from tai42_skeleton.app.route_registry.metadata import DeclaredRouteMetadata
from tai42_skeleton.app.route_registry.route_action import RouteAction
from tai42_skeleton.app.writer_exit import WorkerLeavingError
from tai42_skeleton.operations.errors import BadRequestError, NotSupportedError
from tai42_skeleton.utils.finite_json import refuse_non_finite_floats

if TYPE_CHECKING:
    from tai42_skeleton.operations.registry import OperationMetadata

# Renders any envelope to JSON in one pass, each model in it by its own config, as ``model_dump_json`` renders a model.
_ENVELOPE: Final = TypeAdapter(Any)

# How the render spells a non-finite float, by the config of the model that holds it; a ``None`` and a text may hold
# the same spelling, so only the value itself tells them apart.
_NON_FINITE_SPELLINGS: Final = (b"null", b"NaN", b"Infinity")

# Methods whose adapter reads a JSON request body; a GET reads its typed
# parameters from the query string instead (never a GET body).
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_QUERY_REFUSAL: Final = "invalid query parameters"

# A request-edge extractor: derives an operation's flat kwargs from the raw
# request (header credentials, or a body the operation validates itself). It may
# raise an :class:`OperationError` to reject a malformed input with its status.
ContextExtractor = Callable[[Request], Awaitable[dict[str, Any]]]

# Path-template segment (``{name}`` / ``{name:path}``) → the argument name.
_PATH_PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _path_param_names(path: str) -> tuple[str, ...]:
    return tuple(_PATH_PARAM.findall(path))


# A body that does not parse: ``json.JSONDecodeError`` (and an undecodable byte sequence) is a
# ``ValueError``; a deeply nested body raises ``RecursionError`` out of the decoder. Any other
# exception is a server bug and propagates.
JSON_PARSE_ERRORS = (ValueError, RecursionError)


def _json_object(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise BadRequestError("body must be a JSON object")
    return body


async def read_json_object(request: Request) -> dict[str, Any]:
    """The request body as a JSON object; ``BadRequestError`` for a malformed body or a non-object one.

    The refusal texts carry nothing of the input.
    """
    try:
        body = await request.json()
    except JSON_PARSE_ERRORS as exc:
        raise BadRequestError("invalid JSON body") from exc
    return _json_object(body)


async def read_optional_json_object(request: Request) -> dict[str, Any] | None:
    """The request body as :func:`read_json_object` reads it, ``None`` where the request sent no body."""
    if not (await request.body()).strip():
        return None
    return await read_json_object(request)


def read_query_int(request: Request, key: str) -> int | None:
    """The integer the query's ``key`` names, ``None`` when the query does not carry it.

    A value that is not an integer is a ``BadRequestError`` naming the key, never the value.
    """
    raw = request.query_params.get(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise BadRequestError(f"{key!r} must be an integer") from exc


def is_json_integer(value: object) -> TypeGuard[int]:
    """Whether a decoded JSON value is an integer; ``true`` and ``false`` are not, though a ``bool`` is an ``int``."""
    return isinstance(value, int) and not isinstance(value, bool)


def read_body_int(body: dict[str, Any], key: str) -> int | None:
    """The integer the JSON body's ``key`` holds, ``None`` when the body does not carry it.

    A value that is not an integer is a ``BadRequestError`` naming the key, never the value.
    """
    value = body.get(key)
    if value is None:
        return None
    if not is_json_integer(value):
        raise BadRequestError(f"{key!r} must be an integer")
    return value


def require_body_int(body: dict[str, Any], key: str) -> int:
    """The integer the JSON body's ``key`` holds; one missing or not an integer is a ``BadRequestError``."""
    value = body.get(key)
    if not is_json_integer(value):
        raise BadRequestError(f"body must contain an integer {key!r}")
    return value


async def read_page_window(request: Request) -> dict[str, Any]:
    """A paged door's raw ``?cursor=`` and, only when the query carries it, its integer ``?page_size=``.

    An absent page size is left out of the window; one that is not an integer is :func:`read_query_int`'s 400.
    """
    window: dict[str, Any] = {"cursor": request.query_params.get("cursor")}
    page_size = read_query_int(request, "page_size")
    if page_size is not None:
        window["page_size"] = page_size
    return window


def parse_json_object(raw: bytes) -> dict[str, Any]:
    """``raw`` — body bytes a door already read under its own bound — as a JSON object, by the same rule."""
    try:
        body = json.loads(raw)
    except JSON_PARSE_ERRORS as exc:
        raise BadRequestError("invalid JSON body") from exc
    return _json_object(body)


def validate_body[M: BaseModel](
    model: type[M],
    body: object,
    what: str,
    *,
    error: type[OperationError] = BadRequestError,
    extra: dict[str, object] | None = None,
) -> M:
    """``body`` validated as ``model``; refused as ``error("invalid <what>: <refusals>")`` (:func:`refusals_text`).

    ``error`` is ``BadRequestError`` (400) unless the door answers another status. ``extra`` is merged
    into the refusal's error body. ``body`` is any decoded JSON value: a value that is not an object is
    refused by the model's own rule ("Input should be a valid dictionary or instance of …").
    """
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise error(f"invalid {what}: {refusals_text(model, exc)}", extra=extra) from exc


async def read_body[M: BaseModel](request: Request, model: type[M]) -> M:
    """The request body as ``model``; a 400 naming each refused field's path and error type, never a value."""
    body = await read_json_object(request)
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise BadRequestError("invalid request body", extra={"fields": validation_error_fields(exc)}) from exc


def refuse_unknown_fields(body: dict[str, Any], fields: Collection[str], what: str) -> None:
    """Refuse a hand-read ``body`` naming a key outside ``fields``, as :func:`validate_body` refuses an extra key.

    ``BadRequestError("invalid <what>: Extra inputs are not permitted")``, value-free.
    """
    if not set(body) <= set(fields):
        raise BadRequestError(f"invalid {what}: Extra inputs are not permitted")


def request_with_body(request: Request, body: bytes) -> Request:
    """A request over the same ASGI scope whose body stream yields ``body`` once — the bytes a door already read.

    Built through Starlette's public constructor, so a parser reading ``json()``, ``form()`` or
    ``body()`` of it sees exactly the bytes the door bounded; after the one body message the
    stream reports a disconnect.
    """
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(request.scope, receive)


def _declared_metadata(
    op: OperationMetadata,
    method: str,
    *,
    authed: bool,
    success_status: int,
    request_model: type[BaseModel] | None,
    parses_request: bool,
) -> DeclaredRouteMetadata:
    """The route's behavioral properties taken from the operation, not divined.

    ``error_statuses`` are the statuses answered with the plain ``{"error": ...}``
    envelope this adapter renders: the operation's own typed errors, the ``401``
    the auth edge answers for an authed route, and, where the adapter parses the request
    (``parses_request``: no context extractor replaces the parse), the parse's own refusals —
    the ``422`` of a body or query its model refuses and, for a body read, the ``400`` of a
    malformed body. Three ``503`` answers are NOT among them, each
    declared by its own flag so the emitter publishes what it is: the reload gate's (the
    constant-message reloading envelope with a ``Retry-After`` header), declared by
    ``reload_gated``; the leaving refusal (``{"error": …, "leaving": …}``), declared by
    ``answers_leaving`` for an operation that names :class:`WorkerLeavingError` among its errors,
    and implied for every route holding the writer's exit; and a landed change's owed completion
    (``{"error": …, "completion_owed": true}``), declared by ``answers_completion_owed`` for an
    operation that names a :class:`CompletionOwedError` among its errors.

    ``request_model`` is the model published for THIS route, so ``reads_body`` follows
    the shape the route actually documents.
    """
    answers_leaving = any(issubclass(cls, WorkerLeavingError) for cls in op.error_classes)
    answers_completion_owed = any(issubclass(cls, CompletionOwedError) for cls in op.error_classes)
    statuses: set[int] = {
        cls.status for cls in op.error_classes if not issubclass(cls, (WorkerLeavingError, CompletionOwedError))
    }
    if authed:
        statuses.add(401)
    reads_body = request_model is not None and method in _BODY_METHODS
    if parses_request and (request_model is not None or op.query_model is not None):
        statuses.add(422)
    if parses_request and reads_body:
        statuses.add(400)
    return DeclaredRouteMetadata(
        reload_gated=op.reload_gated,
        holds_writer_exit=op.holds_writer_exit,
        answers_leaving=answers_leaving,
        answers_completion_owed=answers_completion_owed,
        reads_body=reads_body,
        error_statuses=tuple(sorted(statuses)),
        success_status=success_status,
    )


class ParseRefusalError(Exception):
    """A request-parse rejection carrying the exact status + error body its door answers.

    A malformed JSON body (400) or a pydantic validation failure (422). Kept distinct
    from :class:`OperationError` so the handler renders the parse body verbatim while the
    operation's own typed errors keep the ``{"error", **extra}`` shape.
    """

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        """Hold the ``status`` and the JSON ``body`` the door answers."""
        super().__init__()
        self.status = status
        self.body = body


def _query_values(model: type[BaseModel], params: QueryParams) -> dict[str, Any]:
    """The query as ``model`` validates it: a list field's every repetition, any other key's one value.

    A key given more than once that the model takes as no list keeps every value, so the model
    refuses the repetition instead of one value being dropped.
    """
    many = {field.alias or name for name, field in model.model_fields.items() if _takes_many(field.annotation)}
    values: dict[str, Any] = {}
    for key in params:
        given = params.getlist(key)
        values[key] = given if key in many or len(given) > 1 else given[0]
    return values


def parse_query(model: type[BaseModel], params: QueryParams) -> dict[str, Any]:
    """Each field of ``model`` as it validated the query ``params``.

    A query it refuses raises :class:`ParseRefusalError`: ``422 invalid query parameters`` naming its members.
    """
    return _validated(model, _query_values(model, params), _QUERY_REFUSAL)


def _takes_many(annotation: Any) -> bool:
    origin = get_origin(annotation)
    if origin in (Union, UnionType):
        return any(_takes_many(arg) for arg in get_args(annotation))
    return isinstance(origin, type) and issubclass(origin, (Sequence, AbstractSet))


def _validated(model: type[BaseModel], raw: object, refusal: str) -> dict[str, Any]:
    """Each field's value as ``model`` validated ``raw``, a nested model keeping what was set."""
    try:
        return dict(model.model_validate(raw))
    except ValidationError as exc:
        # Field paths + error types only — never the rejected input values, which a
        # pydantic error entry carries and could leak a secret.
        raise ParseRefusalError(422, {"error": refusal, "fields": validation_error_fields(exc)}) from exc


async def _read_operation_kwargs(
    request: Request,
    path_params: tuple[str, ...],
    context_extractor: ContextExtractor | None,
    request_model: type[BaseModel] | None,
    query_model: type[BaseModel] | None,
    reads_body: bool,
) -> dict[str, Any]:
    """Build the operation's flat kwargs from the HTTP edge.

    The path params, plus EITHER the context-extractor's result OR the request model's fields
    (the body, or a read's query) and the query model's fields, OR nothing.

    An :class:`OperationError` the extractor raises is re-raised for the handler to map to
    its status. A malformed JSON body or a pydantic ``ValidationError`` raises a
    :class:`ParseRefusalError` carrying the status + body the handler returns (a validation
    failure yields field paths + types only, never the rejected input values).
    """
    kwargs: dict[str, Any] = {name: request.path_params[name] for name in path_params}
    if context_extractor is not None:
        # A request-shaped input (header credentials, a body the operation validates
        # itself with its own error classes) is derived here at the HTTP edge and passed
        # to the operation as flat kwargs — the operation stays request-free. The
        # extractor REPLACES the default model parse; both models are then metadata only
        # (the emitted spec). A typed error the extractor raises is re-raised for the
        # handler to map to its status.
        extra = await context_extractor(request)
        kwargs.update(extra)
        return kwargs
    if request_model is not None and reads_body:
        try:
            body = await request.json()
        except JSON_PARSE_ERRORS as exc:
            raise ParseRefusalError(400, {"error": "malformed request body"}) from exc
        kwargs.update(_validated(request_model, body, "invalid request body"))
    elif request_model is not None:
        kwargs.update(parse_query(request_model, request.query_params))
    if query_model is not None:
        kwargs.update(parse_query(query_model, request.query_params))
    return kwargs


def _build_handler(
    op: OperationMetadata,
    method: str,
    path_params: tuple[str, ...],
    context_extractor: ContextExtractor | None = None,
    response_headers: dict[str, str] | None = None,
    success_status: int = 200,
    request_model: type[BaseModel] | None = None,
) -> Callable[[Request], Awaitable[Response]]:
    reads_body = method in _BODY_METHODS

    async def handler(request: Request) -> Response:
        # A ``reload_gated`` operation's 503 is the route surface's, and a ``holds_writer_exit``
        # operation's leaving 503 is the route surface's the same way: ``custom_route`` wraps
        # this handler from the declared metadata.
        try:
            kwargs = await _read_operation_kwargs(
                request, path_params, context_extractor, request_model, op.query_model, reads_body
            )
            result = await op.func(**kwargs)
        except OperationError as exc:
            # A typed error from the extractor or the operation — ``exc.extra`` carries
            # any additional error-body fields the operation opted into (e.g. a stable UI
            # ``code``); empty for the common error.
            return JSONResponse({"error": exc.message, **exc.extra}, status_code=exc.status)
        except (NotConfiguredError, DatabaseNotConfiguredError) as exc:
            # The text names the env var to set: the deployment lacks the capability until it is.
            return JSONResponse({"error": str(exc)}, status_code=NotSupportedError.status)
        except ParseRefusalError as parse:
            return JSONResponse(parse.body, status_code=parse.status)

        # ``response_headers`` ride the SUCCESS response only (a caching directive the route's read carries); an
        # error response is uncached and unadorned. ``success_status`` is the operation's
        # own success code — 200 for the common enveloped read/write, or an
        # accepted-but-detached ``202`` (the background tool-run submit door).
        return Response(
            _render_envelope(result),
            status_code=success_status,
            headers=response_headers,
            media_type="application/json",
        )

    handler.__name__ = op.name
    handler.__doc__ = op.func.__doc__
    return handler


def _render_envelope(result: object) -> bytes:
    # A result holding a non-finite float is refused: a server error, never a silent ``null``.
    data = _wire_result(result)
    rendered = _ENVELOPE.dump_json({"data": data})
    if any(spelling in rendered for spelling in _NON_FINITE_SPELLINGS):
        refuse_non_finite_floats(_ENVELOPE.dump_python(data), "the operation's result")
    return rendered


def _wire_result(result: object) -> object:
    # A live fastmcp media object (``Image`` / ``Audio`` / ``File``) is not
    # JSON-native — fastmcp's own media-to-content conversion runs only on the MCP
    # tool edge, which the HTTP envelope bypasses. Convert it to its MCP content
    # model first (the same wire shape the direct tool-run path emits), so an
    # operation returning ``str | MediaBlock`` (``get_resource_by_id``) serves media
    # over HTTP as ``{"type": "image"|"audio"|"resource", ...}`` rather than raising.
    # Every existing operation returns dicts/lists/models, so this branch is a no-op
    # for them.
    if isinstance(result, Image):
        result = result.to_image_content()
    elif isinstance(result, Audio):
        result = result.to_audio_content()
    elif isinstance(result, File):
        result = result.to_resource_content()
    return result


def attach_operation_route(op: OperationMetadata, *, path: str, method: str) -> tuple[str, ...]:
    """Attach the route ``op`` is served at to its record and return the route's path parameter names.

    The tool-edge authorization synthesizes a dispatch's concrete path from the template attached here and resolves it
    under the method, so every route serving an operation attaches both, as it registers, on each (re)load.
    """
    op.route_template = path
    op.http_method = method.upper()
    return _path_param_names(path)


def register_operation_route(
    app: Any,
    op: OperationMetadata,
    *,
    path: str,
    method: str,
    door: str,
    tags: list[str] | None = None,
    authed: bool = True,
    context_extractor: ContextExtractor | None = None,
    request_model: type[BaseModel] | None = None,
    response_headers: dict[str, str] | None = None,
    success_status: int = 200,
    action: RouteAction | None = None,
    self_service: bool = False,
    any_authenticated: bool = False,
    pre_auth: bool = False,
) -> Callable[[Request], Awaitable[Response]]:
    """Register ``op`` as an HTTP route at ``path``/``method`` and return the handler.

    A DELETE route whose operation does not declare ``destructive`` is a registration-time
    error, and so is a GET route whose operation declares it (a read is never
    destructive). ``action`` is the ORTHOGONAL authorization action-class
    (``read``/``write``, which must match the method, or the admin-only ``fenced``/``secret``
    fence), declared by every authed route — it never touches the ``destructive`` bool, so a
    ``secret`` GET never trips the GET-destructive guard. The operation's route template
    + method are attached to its metadata so the tool-edge authorization can synthesize the concrete resource path.

    ``context_extractor`` derives the operation's non-path kwargs from the raw
    request when they are not a plain request-model parse (header credentials, or a
    body the operation validates itself with its own error classes); when given it
    REPLACES the default model parse and ``request_model`` and the operation's
    ``query_model`` become spec metadata only.

    ``request_model`` is the model published (and, absent a ``context_extractor``,
    parsed) for THIS route; ``None`` inherits the operation's own. A GET fetch door and
    a POST render door registered over one operation whose ``request_model`` is the POST
    body override the GET's to publish only its narrower query. The operation's
    ``query_model`` is parsed from the query on any method.

    ``response_headers`` are static headers stamped on the SUCCESS response only (a
    caching directive the route's read carries, e.g. ``cache-control: no-cache``) —
    the enveloping/status stay the adapter's, so the route surface is unchanged
    apart from the declared headers.

    ``success_status`` is the HTTP status the enveloped success answers with;
    it defaults to ``200`` and is set to ``202`` for an accepted-but-detached
    submission (the background tool-run submit door), so that door answers
    ``202`` rather than ``200``.

    ``door`` is the registry name of the door the route is entered through. ``self_service``,
    ``any_authenticated`` and ``pre_auth`` declare the route's reach and
    pass through to ``custom_route`` unchanged (see :class:`tai42_contract.app.facets.AppHttp`).
    """
    method_upper = method.upper()
    if method_upper == "GET" and op.destructive:
        raise ValueError(
            f"operation {op.name!r} is registered on GET {path} but declares destructive=True; "
            "a read operation is never destructive."
        )
    if method_upper == "DELETE" and not op.destructive:
        raise ValueError(
            f"operation {op.name!r} is registered on DELETE {path} but does not declare destructive=True; "
            "a delete operation is always destructive."
        )

    path_params = attach_operation_route(op, path=path, method=method_upper)

    route_request_model = request_model if request_model is not None else op.request_model
    handler = _build_handler(
        op, method_upper, path_params, context_extractor, response_headers, success_status, route_request_model
    )
    route_tags = tags if tags is not None else list(op.tags)
    # Register over the concrete HttpSurface directly: the concrete app exposes it
    # as ``_http_surface``, the offline spec harness as ``.http``; either way the
    # resolved surface carries the ``declared`` / ``destructive`` metadata seam.
    surface = getattr(app, "_http_surface", None) or app.http
    decorator = surface.custom_route(
        path,
        methods=[method_upper],
        name=op.name,
        door=door,
        summary=op.summary,
        tags=route_tags,
        request_model=route_request_model,
        response_model=op.response_model,
        query_model=op.query_model,
        authed=authed,
        destructive=op.destructive,
        action=action,
        self_service=self_service,
        any_authenticated=any_authenticated,
        pre_auth=pre_auth,
        no_body_reason=op.no_body_reason,
        enveloped=op.enveloped,
        declared=_declared_metadata(
            op,
            method_upper,
            authed=authed,
            success_status=success_status,
            request_model=route_request_model,
            parses_request=context_extractor is None,
        ),
    )
    return decorator(handler)
