"""Derives a callable's presented input/output JSON schema and its concrete-annotation signature.

Reads the files a call gives where an input schema marks them.
"""

import functools
import inspect
import keyword
from collections.abc import Callable, Iterator, Mapping
from typing import Annotated, Any, Final

from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.function_parsing import ParsedFunction
from fastmcp.utilities.types import get_cached_typeadapter
from pydantic import WithJsonSchema
from tai42_contract.interactions import MEDIA_ID_RE
from tai42_kit.interactions.form_fields import FormFields
from tai42_kit.utils.lc import resolved_type_hints
from tai42_kit.utils.unset import UNSET

from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.interactions.served_reference import deployment_media_id
from tai42_skeleton.tools.binding.errors import SchemaSignatureError

#: The key a JSON schema carries where a file stands, so a schema form knows the field for the attach control.
ATTACHMENT_ANNOTATION_KEY: Final = "x-tai42-attachment"

_VAR_PARAM_KINDS = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)

# The root keywords a signature can carry: the rest (combinators, ``patternProperties``,
# ``$defs``, ...) constrain the object in ways named arguments cannot present.
_SIGNATURE_ROOT_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "title",
        "description",
        "$schema",
        "$comment",
        "examples",
    }
)


def _derive_input_schema(func: Callable[..., Any]) -> dict[str, Any]:
    """JSON schema of the arguments a caller gives of ``func``'s PRESENTED signature.

    Derived via ``get_cached_typeadapter`` (the adapter fastmcp builds tools on), which
    follows ``__signature__`` / ``__wrapped__``. A parameter the server injects (a Context, a
    ``Depends``) is left out as fastmcp leaves it out, so a type hint of one that does not
    resolve is not read; titles stay. Never inspects the raw implementation body — extensions
    legitimately implement with ``*args/**kwargs`` behind a concrete makefun-presented
    signature, and reading the impl would wrongly reject them.
    """
    return get_cached_typeadapter(without_injected_parameters(func)).json_schema()


def _injected_parameters(func: Callable[..., Any]) -> frozenset[str]:
    """The names of ``func``'s parameters the server injects, which no caller gives."""
    given = inspect.signature(without_injected_parameters(func)).parameters
    return frozenset(inspect.signature(func).parameters) - frozenset(given)


def schema_signature(schema: Mapping[str, Any]) -> inspect.Signature:
    """A keyword-only signature presenting ``schema``'s properties as named arguments, in property order.

    Each parameter is annotated with its property subschema verbatim, so the input schema derived
    from the signature is ``schema``'s properties, ``required`` and ``additionalProperties: false``.
    A required name has no default; every other one defaults to
    :data:`~tai42_kit.utils.unset.UNSET`. A schema that named arguments cannot present raises
    :class:`~tai42_skeleton.tools.binding.errors.SchemaSignatureError`.
    """
    _check_signature_root(schema)
    properties: Mapping[str, Any] = schema.get("properties", {})
    required = list(schema.get("required", []))
    for name in required:
        if name not in properties:
            raise SchemaSignatureError(f"required name {name!r} is not a property")
    return inspect.Signature(
        [_property_parameter(name, subschema, required=name in required) for name, subschema in properties.items()]
    )


def _check_signature_root(schema: Mapping[str, Any]) -> None:
    """Raise :class:`SchemaSignatureError` unless ``schema``'s root is a closed object named arguments can present."""
    if schema.get("type") != "object":
        raise SchemaSignatureError('the schema root must be "type": "object"')
    if schema.get("additionalProperties") is not False:
        raise SchemaSignatureError('the schema must set "additionalProperties": false')
    for key in schema:
        if key not in _SIGNATURE_ROOT_KEYWORDS:
            raise SchemaSignatureError(f"the schema root keyword {key!r} cannot be presented as named arguments")


def _property_parameter(name: str, subschema: Any, *, required: bool) -> inspect.Parameter:
    """The keyword-only parameter presenting property ``name``; raise :class:`SchemaSignatureError` when it cannot."""
    if not isinstance(subschema, dict):
        raise SchemaSignatureError(f"property {name!r} must hold an object schema")
    if _holds_ref(subschema):
        raise SchemaSignatureError(f"property {name!r} holds a $ref")
    if not name.isidentifier() or keyword.iskeyword(name):
        raise SchemaSignatureError(f"property name {name!r} is not a valid parameter name")
    annotation = Annotated[Any, WithJsonSchema(subschema)]
    default = inspect.Parameter.empty if required else UNSET
    return inspect.Parameter(name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation, default=default)


def _holds_ref(node: Any) -> bool:
    if isinstance(node, dict):
        return "$ref" in node or any(_holds_ref(value) for value in node.values())
    if isinstance(node, list):
        return any(_holds_ref(value) for value in node)
    return False


def _drop_empty_required(schema: dict[str, Any]) -> None:
    """Normalize an empty ``required`` list to no key at all.

    Removing a default-less reserved param can empty ``required``, and a baseline with no
    required params carries no ``required`` key — they must compare equal.
    """
    if schema.get("required") == []:
        del schema["required"]


def _parse_tool_function(func: Callable[..., Any]) -> ParsedFunction:
    """FastMCP's parse of ``func`` as a tool, with the root as open as the function's.

    A trailing ``**extra: T`` presents an object root that takes every undeclared key as a
    ``T``. ``*args`` has no name a JSON object could carry, so a function taking it is
    refused loudly.
    """
    _refuse_var_positional(func)
    return ParsedFunction.from_function(presented_function(func), validate=False)


def _refuse_var_positional(func: Callable[..., Any]) -> None:
    for param in inspect.signature(func).parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            raise TaiValidationError(
                f"tool function {getattr(func, '__name__', func)!r} takes *{param.name}; "
                "a tool takes named arguments only, so *args is not supported"
            )


def _derive_output_schema(func: Callable[..., Any]) -> dict[str, Any] | None:
    """The tool OUTPUT schema FastMCP would derive from ``func``'s return type.

    ``None`` when the return is unannotated. A non-object return comes back as a WRAPPED
    ``{... "x-fastmcp-wrap-result": true}`` object schema. Derived from the FUNCTION (not a
    registered ``Tool``) because branch tools are bound BEFORE the base, so the base is not
    yet a registered tool at propagation time.
    """
    return _parse_tool_function(func).output_schema


def _declares_own_output_schema(func: Callable[..., Any], base_output_schema: dict[str, Any] | None) -> bool:
    """Whether ``func`` genuinely declares its OWN object output schema.

    A real object return other than ``base_output_schema``, the one its base's return declares,
    and not the auto-wrapped placeholder for a non-object/absent return. A branch that declares
    its own KEEPS it; only a branch that declares none may inherit the base tool's output schema.
    """
    schema = _derive_output_schema(func)
    return schema is not None and not schema.get("x-fastmcp-wrap-result") and schema != base_output_schema


def presented_function(func: Callable[..., Any]) -> Callable[..., Any]:
    """``func``, or where it is an object made with ``functools.update_wrapper`` a function that calls it.

    FastMCP reads an object's arguments from its ``__call__``; the function presents the signature
    the object presents, that of the function it wraps.
    """
    if inspect.isroutine(func) or isinstance(func, functools.partial) or not hasattr(func, "__wrapped__"):
        return func

    @functools.wraps(func)
    async def call_async(*args: Any, **kwargs: Any) -> Any:
        return await func(*args, **kwargs)

    @functools.wraps(func)
    def call(*args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    return call_async if inspect.iscoroutinefunction(func.__call__) else call


def _declaring_function(func: Callable[..., Any]) -> Callable[..., Any]:
    """The callable whose type hints are those of the parameters ``func``'s signature presents.

    A partial holds no hints, and an object's own are its class's attributes. An object made with
    ``functools.update_wrapper`` presents the signature of the function it wraps and holds its hints.
    """
    if isinstance(func, functools.partial):
        return func.func
    if inspect.isroutine(func) or hasattr(func, "__wrapped__"):
        return func
    return func.__call__


def _resolved_signature(func: Callable[..., Any]) -> inspect.Signature:
    """``func``'s signature with every annotation resolved to a CONCRETE type.

    A tool declared under ``from __future__ import annotations`` carries its return and
    parameter annotations as STRING forward-refs (e.g. ``"ExecResult"``). A makefun-built
    wrapper carrying that raw signature — a branch's runner of a transformed tool, or the
    dispatch validation wrapper — runs in a namespace whose globals do not contain those names, so a downstream
    pydantic ``TypeAdapter`` (schema parse or argument validation) evaluates the string in
    the wrong namespace and raises a bare ``NameError``. Resolving the hints here against the
    ORIGINAL function's own module globals turns the strings into real types the wrapper can
    carry in any namespace — :func:`~tai42_kit.utils.lc.resolved_type_hints` evaluates them in
    the module ``func.__module__`` names, which for a makefun extension branch is the wrapped
    tool's. An unannotated parameter keeps its empty annotation. An unresolvable hint raises
    loudly.
    """
    hints = resolved_type_hints(_declaring_function(func))
    signature = inspect.signature(func)
    parameters = [
        param.replace(annotation=hints.get(param.name, param.annotation)) for param in signature.parameters.values()
    ]
    declared = signature.return_annotation
    # FastMCP takes a tool's return from its signature, and from its hints only where that is a string.
    returned = hints.get("return", declared) if isinstance(declared, str) else declared
    return signature.replace(parameters=parameters, return_annotation=returned)


def marks_a_file(schema: dict[str, Any]) -> bool:
    """Whether the input ``schema`` marks a file at any place of the arguments."""
    return any(map(_is_marked, FormFields(schema).reach([schema])))


def marked_references(schema: dict[str, Any], arguments: Mapping[str, Any]) -> dict[str, str]:
    """The files ``arguments`` give where the input ``schema`` marks one: each reference as written, with its media id.

    A reference is a string that is a media id or a served reference of this deployment; any other value
    at a marked place is passed over.
    """
    references: dict[str, str] = {}
    for value in _marked_strings(FormFields(schema), [schema], arguments):
        media_id = value if MEDIA_ID_RE.fullmatch(value) else deployment_media_id(value)
        if media_id is not None:
            references[value] = media_id
    return references


def _marked_strings(fields: FormFields, schemas: list[Any], value: Any) -> Iterator[str]:
    """Every string in ``value``, which ``schemas`` describe, that stands at a marked place."""
    parts = fields.parts(schemas)
    if isinstance(value, str):
        if any(map(_is_marked, parts)):
            yield value
    elif isinstance(value, Mapping):
        for name, member in value.items():
            yield from _marked_strings(fields, fields.within(parts, name), member)
    elif isinstance(value, (list, tuple)):
        for place, item in enumerate(value):
            yield from _marked_strings(fields, fields.within(parts, place), item)


def _is_marked(node: Mapping[str, Any]) -> bool:
    return node.get(ATTACHMENT_ANNOTATION_KEY) is True
