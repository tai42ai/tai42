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
from typing import TYPE_CHECKING, Annotated, Any, TypeGuard, Union, get_args, get_origin

from fastmcp.utilities.types import Audio, File, Image
from pydantic import BaseModel, RootModel, Tag, ValidationError
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Message
from tai42_contract.errors import CompletionOwedError, OperationError

from tai42_skeleton.app.route_registry import DeclaredRouteMetadata, RouteAction
from tai42_skeleton.app.writer_exit import WorkerLeavingError
from tai42_skeleton.operations.errors import BadRequestError

if TYPE_CHECKING:
    from tai42_skeleton.operations.registry import OperationMetadata

# Methods whose adapter reads a JSON request body; a GET reads its typed
# parameters from the query string instead (never a GET body).
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# A request-edge extractor: derives an operation's flat kwargs from the raw
# request (header credentials, or a body the operation validates itself). It may
# raise an :class:`OperationError` to reject a malformed input with its status.
ContextExtractor = Callable[[Request], Awaitable[dict[str, Any]]]

# Path-template segment (``{name}`` / ``{name:path}``) → the argument name.
_PATH_PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _path_param_names(path: str) -> tuple[str, ...]:
    return tuple(_PATH_PARAM.findall(path))


def validation_error_fields(exc: ValidationError) -> list[dict[str, Any]]:
    """Field paths + error types from a pydantic ``ValidationError``, values stripped.

    A pydantic v2 error entry carries the offending ``input`` (and a ``ctx`` that can
    hold values), and ``str(exc)`` renders them inline — a secret in a rejected field
    (e.g. a connector ``config_values`` value) would otherwise ride the 400/422 body.
    This yields only the dotted field ``loc`` and the error ``type`` per entry, so a
    client learns WHICH field failed and HOW, never WHAT was sent.
    """
    return [{"loc": list(error["loc"]), "type": error["type"]} for error in exc.errors(include_url=False)]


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
    model: type[M], body: object, what: str, *, error: type[OperationError] = BadRequestError
) -> M:
    """``body`` validated as ``model``; refused as ``error("invalid <what>: <refusals>")`` (:func:`refusals_text`).

    ``error`` is ``BadRequestError`` (400) unless the door answers another status. ``body`` is any
    decoded JSON value: a value that is not an object is refused by the model's own rule ("Input
    should be a valid dictionary or instance of …").
    """
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise error(f"invalid {what}: {refusals_text(model, exc)}") from exc


def refusals_text(annotation: Any, exc: ValidationError) -> str:
    """Each refusal of ``exc`` as ``<declared field path>: <rule>``, joined by ``"; "``.

    ``annotation`` is the type the refused value was validated as: a model, or any annotation a
    ``TypeAdapter`` validates.

    The path steps through a list item's index and through the tag of a discriminated union's chosen
    variant, and stops at content the caller chose: a mapping key or a key that names no declared
    field. The path carries no input value, and a union's unknown tag is rendered from the error's
    context. The rule is the error's own text, shown as written: a validator's ``ValueError`` text as
    its author wrote it, and pydantic's text, which for some types quotes part of the input (a UUID's
    first invalid character).
    """
    return "; ".join(_refusal(annotation, error["loc"], _rule_text(error)) for error in exc.errors())


def refuse_unknown_fields(body: dict[str, Any], fields: Collection[str], what: str) -> None:
    """Refuse a hand-read ``body`` naming a key outside ``fields``, as :func:`validate_body` refuses an extra key.

    ``BadRequestError("invalid <what>: Extra inputs are not permitted")``, value-free.
    """
    if not set(body) <= set(fields):
        raise BadRequestError(f"invalid {what}: Extra inputs are not permitted")


def _refusal(annotation: Any, loc: tuple[int | str, ...], msg: str) -> str:
    """``<declared field path>: <rule>``, or the rule alone when the path names no declared field."""
    path: list[str] = []
    discriminator: Any = None
    for part in loc:
        step = _path_step(annotation, discriminator, part)
        if step is None:
            break
        shown, annotation, discriminator = step
        if shown:
            path.append(str(part))
    return f"{'.'.join(path)}: {msg}" if path else msg


def _path_step(annotation: Any, discriminator: Any, part: int | str) -> tuple[bool, Any, Any] | None:
    """One location ``part`` read against ``annotation``: whether it is shown, and where it leads.

    The step leads to the next annotation and the discriminator it carries; ``None`` where the path
    stops: a key the caller chose, an unknown tag, or a plain union's member.
    """
    if _is_model(annotation):
        field = annotation.model_fields.get(part) if isinstance(part, str) else None
        if field is not None:
            return True, field.annotation, field.discriminator
        if issubclass(annotation, RootModel):
            root = annotation.model_fields["root"]
            return _path_step(root.annotation, root.discriminator, part)
        return None
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        inner, *metadata = args
        declared = (meta.discriminator for meta in metadata if isinstance(meta, FieldInfo) and meta.discriminator)
        return _path_step(inner, next(declared, discriminator), part)
    if origin is Union or origin is UnionType:
        members = [member for member in args if member is not type(None)]
        if len(members) == 1:
            return _path_step(members[0], discriminator, part)
        variant = _tagged_variant(members, discriminator, part)
        return None if variant is None else (False, variant, None)
    if isinstance(part, int) and origin in (list, set, frozenset, Sequence, AbstractSet):
        return True, args[0] if args else Any, None
    if isinstance(part, int) and origin is tuple and args:
        variadic = len(args) == 2 and args[1] is Ellipsis
        if variadic or part < len(args):
            return True, args[0] if variadic else args[part], None
    return None


def _tagged_variant(members: list[Any], discriminator: Any, tag: int | str) -> Any:
    """The member of a discriminated union whose tag is ``tag``, else ``None``.

    A callable discriminator's member carries the tag in its ``Tag``; a field discriminator's member
    carries it in that field's literal.
    """
    for member in members:
        target, *metadata = get_args(member) if get_origin(member) is Annotated else (member,)
        tags = [meta.tag for meta in metadata if isinstance(meta, Tag)]
        if tags:
            if tag in tags:
                return target
            continue
        if isinstance(discriminator, str) and _is_model(target):
            tag_field = target.model_fields.get(discriminator)
            if tag_field is not None and tag in get_args(tag_field.annotation):
                return target
    return None


def _is_model(annotation: Any) -> TypeGuard[type[BaseModel]]:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _rule_text(error: ErrorDetails) -> str:
    """The violated rule of one pydantic error, without the input.

    A discriminated union's unknown-tag message quotes the sent tag, so it is rendered from the
    error's context: the discriminator and the expected tags.
    """
    if error["type"] == "union_tag_invalid":
        ctx = error.get("ctx") or {}
        return f"{ctx['discriminator']} must be one of the expected tags: {ctx['expected_tags']}"
    return error["msg"]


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
) -> DeclaredRouteMetadata:
    """The route's behavioral properties taken from the operation, not divined.

    ``error_statuses`` are the statuses answered with the plain ``{"error": ...}``
    envelope this adapter renders: the operation's own typed errors, plus the ``401``
    the auth edge answers for an authed route. Three ``503`` answers are NOT among them, each
    declared by its own flag so the emitter publishes what it is: the reload gate's (the
    constant-message reloading envelope with a ``Retry-After`` header), declared by
    ``reload_gated``; the leaving refusal (``{"error": …, "leaving": …}``), declared by
    ``answers_leaving`` for an operation that names :class:`WorkerLeavingError` among its errors,
    and implied for every route holding the writer's exit; and a landed change's owed completion,
    declared by ``answers_completion_owed`` for an operation that names a
    :class:`CompletionOwedError` among its errors.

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
    return DeclaredRouteMetadata(
        reload_gated=op.reload_gated,
        holds_writer_exit=op.holds_writer_exit,
        answers_leaving=answers_leaving,
        answers_completion_owed=answers_completion_owed,
        reads_body=reads_body,
        error_statuses=tuple(sorted(statuses)),
        success_status=success_status,
    )


class _ParseError(Exception):
    """A request-parse rejection carrying the exact status + error body the handler returns.

    A malformed JSON body (400) or a pydantic validation failure (422). Kept distinct
    from :class:`OperationError` so the handler renders the parse body verbatim while the
    operation's own typed errors keep the ``{"error", **extra}`` shape.
    """

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        super().__init__()
        self.status = status
        self.body = body


async def _read_operation_kwargs(
    request: Request,
    path_params: tuple[str, ...],
    context_extractor: ContextExtractor | None,
    request_model: type[BaseModel] | None,
    reads_body: bool,
) -> dict[str, Any]:
    """Build the operation's flat kwargs from the HTTP edge.

    The path params, plus EITHER the context-extractor's result OR the parsed
    request-model dict OR nothing.

    An :class:`OperationError` the extractor raises is re-raised for the handler to map to
    its status. A malformed JSON body or a pydantic ``ValidationError`` raises a
    :class:`_ParseError` carrying the status + body the handler returns (a validation
    failure yields field paths + types only, never the rejected input values).
    """
    kwargs: dict[str, Any] = {name: request.path_params[name] for name in path_params}
    if context_extractor is not None:
        # A request-shaped input (header credentials, a body the operation validates
        # itself with its own error classes) is derived here at the HTTP edge and passed
        # to the operation as flat kwargs — the operation stays request-free. The
        # extractor REPLACES the default request-model parse; ``request_model`` is then
        # metadata only (the emitted spec's requestBody). A typed error the extractor
        # raises is re-raised for the handler to map to its status.
        extra = await context_extractor(request)
        kwargs.update(extra)
    elif request_model is not None:
        try:
            raw = await request.json() if reads_body else dict(request.query_params)
        except Exception as exc:
            raise _ParseError(400, {"error": "malformed request body"}) from exc
        try:
            model = request_model.model_validate(raw)
        except ValidationError as exc:
            # Field paths + error types only — never the rejected input values, which a
            # pydantic error entry carries and could leak a secret.
            raise _ParseError(422, {"error": validation_error_fields(exc)}) from exc
        kwargs.update(model.model_dump())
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
            kwargs = await _read_operation_kwargs(request, path_params, context_extractor, request_model, reads_body)
            result = await op.func(**kwargs)
        except OperationError as exc:
            # A typed error from the extractor or the operation — ``exc.extra`` carries
            # any additional error-body fields the operation opted into (e.g. a stable UI
            # ``code``); empty for the common error.
            return JSONResponse({"error": exc.message, **exc.extra}, status_code=exc.status)
        except _ParseError as parse:
            return JSONResponse(parse.body, status_code=parse.status)

        # ``response_headers`` ride the SUCCESS response only (a caching directive the route's read carries); an
        # error response is uncached and unadorned. ``success_status`` is the operation's
        # own success code — 200 for the common enveloped read/write, or an
        # accepted-but-detached ``202`` (the background tool-run submit door).
        return JSONResponse({"data": _serialize(result)}, status_code=success_status, headers=response_headers)

    handler.__name__ = op.name
    handler.__doc__ = op.func.__doc__
    return handler


def _serialize(result: object) -> Any:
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
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return result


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

    A DELETE route auto-forces the ``destructive`` spec-surface bool on the operation;
    a GET route that declares ``destructive`` is a registration-time error (a read is
    never destructive). ``action`` is the ORTHOGONAL authorization action-class
    (``read``/``write`` derived from the method, or the admin-only ``fenced``/``secret``
    fence declared explicitly) — it never touches the ``destructive`` bool, so a
    ``secret`` GET never trips the GET-destructive guard. The operation's route template
    + method + path params are attached to its metadata so the tool-edge authorization
    can synthesize the concrete resource path.

    ``context_extractor`` derives the operation's non-path kwargs from the raw
    request when they are not a plain request-model parse (header credentials, or a
    body the operation validates itself with its own error classes); when given it
    REPLACES the default request-model parse and ``request_model`` becomes spec
    metadata only.

    ``request_model`` is the model published (and, absent a ``context_extractor``,
    parsed) for THIS route; ``None`` inherits the operation's own. A GET fetch door and
    a POST render door registered over one operation whose ``request_model`` is the POST
    body override the GET's to publish only its narrower query.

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
    if method_upper == "DELETE":
        op.destructive = True

    path_params = _path_param_names(path)
    op.route_template = path
    op.http_method = method_upper
    op.path_params = path_params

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
            op, method_upper, authed=authed, success_status=success_status, request_model=route_request_model
        ),
    )
    return decorator(handler)
