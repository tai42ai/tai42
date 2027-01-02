"""Adapt an MCP tool descriptor into a callable that dispatches through the connector-aware auth path."""

import contextlib
import copy
import functools
import keyword
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from inspect import Parameter, Signature
from typing import Annotated, Any, Final, NamedTuple, cast

import mcp
from fastmcp.tools.base import ToolResult
from makefun import create_function
from pydantic import TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from tai42_contract.connectors.errors import ConnectionRefusedByResolverError
from tai42_contract.errors import ClientDisconnectedError, ClientRequestNotRunError, error_kind
from tai42_contract.manifest import TaiMCPConfig
from tai42_contract.monitoring import MonitoringLevel, Span, SpanKind
from tai42_contract.retry import FailureState, failure_state, note_failure_state
from tai42_contract.secrets import SecretValue, contains_secrets
from tai42_contract.tools import current_extras
from tai42_kit.clients.impl.mcp import FastMCPClient
from tai42_kit.model_refusals import refusals_text
from tai42_kit.utils.data.json_schema_util import json_schema_to_pydantic_model
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema
from tai42_kit.utils.data.mcp_output_util import (
    extract_tool_error,
    extract_tool_output,
    tool_has_error,
)
from tai42_kit.utils.data.recorded_arguments import recorded_arguments
from tai42_kit.utils.data.secret_argument import SecretArgument, validate_revealed
from tai42_kit.utils.data.string_util import makefun_func_name
from tai42_kit.utils.error_text import error_text
from tai42_kit.utils.unset import UNSET, without_unset

from tai42_skeleton.connectors.command_entry import CommandServerEntry, entry_transport
from tai42_skeleton.connectors.command_requests import call_command_entry
from tai42_skeleton.connectors.command_server.refusals import CommandServerRefusedError
from tai42_skeleton.connectors.entry_settings import entry_settings
from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorInsufficientScopeError,
)
from tai42_skeleton.connectors.structured_errors import (
    managed_auth_error_result,
    mcp_dispatch_failed_result,
    upstream_mcp_unavailable_result,
)
from tai42_skeleton.connectors.token_injection import (
    McpDispatchError,
    call_with_auth,
    check_managed_transport,
)
from tai42_skeleton.exceptions.exceptions import TaiValidationError, ToolInputRefusedError
from tai42_skeleton.monitoring import get_monitoring
from tai42_skeleton.tools import mcp_health
from tai42_skeleton.tools.adapters.input_root import InputRoot, advertised, extra_parameter, input_root
from tai42_skeleton.tools.mcp_start import McpStartPending

logger = logging.getLogger(__name__)

# C0 controls (incl. CR/LF), DEL, and the Unicode line-boundary characters
# (U+0085 NEL, U+2028 LINE SEPARATOR, U+2029 PARAGRAPH SEPARATOR), each mapped to
# a visible ``\x``-prefixed hex escape so an untrusted name cannot inject a line break.
_LOG_ESCAPE = {c: f"\\x{c:02x}" for c in (*range(0x20), 0x7F, 0x85, 0x2028, 0x2029)}


def _log_safe(name: str) -> str:
    """A downstream-advertised tool name rendered safe for a log line.

    Its control and line-boundary characters cannot forge or split a log record. Downstream names are untrusted.
    """
    return name.translate(_LOG_ESCAPE)


def _exposed_name(field_name: str, field: FieldInfo) -> str:
    """The signature parameter presented for a model field.

    The presented signature IS the tool's advertised contract, so a usable alias
    (the original JSON property name) is exposed verbatim; an alias that is not a
    valid Python identifier or is a keyword keeps the sanitized field name — an
    inherent limit of callable-shaped contracts. Single source for both the built
    signature and the kwarg lookup that inverts it, so the two cannot drift.
    """
    alias = field.alias
    if alias and alias.isidentifier() and not keyword.iskeyword(alias):
        return alias
    return field_name


def _build_signature(
    shape: InputRoot,
    output_schema: dict[str, Any],
    schema_max_depth: int,
    connection_parameter: Parameter | None = None,
) -> Signature:
    """One keyword parameter per declared field and, for an open root, a trailing ``**extra``.

    Each field's parameter carries its field's type with the field's metadata (value constraints) and
    what the server said of it (:func:`~tai42_skeleton.tools.adapters.input_root.advertised`), and
    takes a platform-marked secret value itself (:data:`SecretArgument`). A required field's
    parameter has no default; every optional one defaults to :data:`UNSET`, the omitted-value
    marker the callable's body drops before it validates the call, so an argument nobody
    supplied is never validated nor sent. A field's authored default is advertised on its
    parameter's schema (``json_schema_extra``), not used as the parameter's value.
    ``connection_parameter``, where given, stands as it is before the ``**extra``, which is named
    apart from it too.
    """
    return_annotation = json_schema_to_pydantic_model(output_schema, "OutputModel", max_depth=schema_max_depth)

    params = []
    for name, field in shape.fields.items():
        params.append(
            Parameter(
                name=_exposed_name(name, field),
                kind=Parameter.KEYWORD_ONLY,
                default=Parameter.empty if field.is_required() else UNSET,
                annotation=Annotated[field.annotation, *field.metadata, advertised(field), SecretArgument],
            )
        )
    if connection_parameter is not None:
        params.append(connection_parameter)
    if shape.is_open:
        params.append(extra_parameter({p.name for p in params}, Annotated[shape.extra_type, SecretArgument]))

    return Signature(parameters=params, return_annotation=return_annotation)


def _build_input_model(tool, schema_max_depth: int, model_name: str = "InputModel") -> Any:
    """The kit's pydantic type for ``tool``'s input: a model, ``dict[str, T]`` for a map root, or a union of them."""
    input_schema_dict = tool.inputSchema or {"type": "object", "properties": {}}
    return json_schema_to_pydantic_model(input_schema_dict, model_name, max_depth=schema_max_depth)


def _wraps_result_envelope(output_schema_dict: dict[str, Any]) -> bool:
    """Whether the child advertised its output under a single ``result`` wrapper.

    A FastMCP server auto-wraps a NON-object tool return (a list or scalar) as
    ``{"result": <value>}`` and flags the wrap with the ``x-fastmcp-wrap-result``
    marker on the advertised object output schema. That marker is the
    AUTHORITATIVE signal — FastMCP itself gates unwrapping on it — so gating
    structurally (an object schema that merely has a ``result`` property) would
    false-fire on a genuine object-returning tool with a ``result`` field and
    wrongly strip its sibling fields / unwrap its value. The mount strips the
    wrapper from BOTH the forwarded schema (:func:`build_output_schema`) and —
    symmetrically — the forwarded value (:func:`_unwrap_result_envelope`), so
    this server's own FastMCP re-wrap produces a single, schema-matching envelope
    instead of a double ``{"result": {"result": ...}}`` the strict-client
    validator rejects.
    """
    return output_schema_dict.get("x-fastmcp-wrap-result") is True


def _unwrap_result_envelope(output: Any) -> Any:
    """Strip the child's single ``result`` wrapper off a forwarded structured value.

    Applied only when the child advertised the wrap (see
    :func:`_wraps_result_envelope`). A ``{"result": <value>}`` dict yields its
    inner value; a ``ToolResult`` whose structured content is that envelope keeps it,
    marked wrapped as FastMCP marks a wrapped result, so its reader unwraps it; any
    other shape — an error response (a ``CallToolResult``, not a plain dict) or a
    value the child did not wrap — passes through untouched.
    """
    if isinstance(output, dict) and set(output) == {"result"}:
        return output["result"]
    if isinstance(output, ToolResult) and set(output.structured_content or {}) == {"result"}:
        return output.model_copy(update={"meta": {"fastmcp": {"wrap_result": True}}})
    return output


def build_output_schema(tool):
    """The output schema the MCP ``tool`` states, out of the ``result`` envelope; empty where it states none."""
    output_schema_dict = tool.outputSchema or {}
    if _wraps_result_envelope(output_schema_dict):
        # Copy the nested schema before annotating it — writing ``$defs`` onto the
        # aliased dict would inject a key into the caller's ``mcp.Tool`` that the
        # server never sent.
        inner_output_schema = {**output_schema_dict["properties"]["result"]}
        if "$defs" in output_schema_dict:
            inner_output_schema["$defs"] = output_schema_dict["$defs"]
        return inner_output_schema
    return output_schema_dict


class _RootReader(NamedTuple):
    """How an input root reads a call: its validator and each exposed parameter's wire key."""

    adapter: TypeAdapter[Any]
    wire_keys: dict[str, str]


@functools.lru_cache(maxsize=1024)
def _root_reader(root: Any, tool_name: str) -> _RootReader:
    fields = input_root(root, tool_name).fields
    # makefun binds kwargs by the EXPOSED signature name; validation keys by alias.
    return _RootReader(
        TypeAdapter(root), {_exposed_name(name, field): field.alias or name for name, field in fields.items()}
    )


def _build_input_value(
    root: Any, tool_name: str, arguments: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The arguments to send and the arguments to record: the caller's, validated against the input root.

    A key the root does not declare is kept when the root is open. Arguments the root does not take
    are refused with a :class:`ToolInputRefusedError`, which shows no value of them. Two keys that
    name one argument (its Python name and its wire name) are refused. The sent
    arguments carry every secret revealed; the recorded ones carry the same values with the
    caller's secret marks in place.
    """
    adapter, wire_keys = _root_reader(root, tool_name)
    data: dict[str, Any] = {}
    given_as: dict[str, str] = {}
    for key, value in arguments.items():
        wire_key = wire_keys.get(key, key)
        if wire_key in given_as:
            raise TaiValidationError(f"{given_as[wire_key]!r} and {key!r} both name the argument {wire_key!r}")
        given_as[wire_key] = key
        data[wire_key] = value
    marked = contains_secrets(data)
    try:
        validated = validate_revealed(adapter.validate_python, data) if marked else adapter.validate_python(data)
    except ValidationError as exc:
        raise ToolInputRefusedError(refusals_text(root, exc, given=data)) from exc
    # What the caller supplied is sent as validated, an explicit ``null`` or a value equal to a
    # default included; a field nobody supplied stays off the wire (the child fills it).
    wire = adapter.dump_python(validated, exclude_unset=True, by_alias=True)
    return (wire, _remark(wire, data)) if marked else (wire, wire)


def _remark(sent: Any, given: Any) -> Any:
    """``sent`` with each value the caller gave as a secret mark put back as that mark.

    Walks dict keys and list/tuple positions the way the marks are revealed.
    """
    if isinstance(given, SecretValue):
        return given
    if isinstance(sent, dict) and isinstance(given, dict):
        return {key: _remark(value, given[key]) if key in given else value for key, value in sent.items()}
    if isinstance(sent, list) and isinstance(given, list | tuple):
        return [_remark(value, mark) for value, mark in zip(sent, given, strict=True)]
    return sent


# -- The answer as it was sent ------------------------------------------------

SENT_ANSWER: Final = "tai42/sent_answer"
"""The key of a call's ``extras`` a :class:`SentAnswer` travels under."""


@dataclass
class SentAnswer:
    """A mounted tool's answer as its server sent it, held for a caller that hands an empty one in the call's extras.

    ``content`` is ``None`` while no mounted tool has answered. ``value`` is what the adapter returned for that
    content, as it was then: a copy, so whoever changes the returned value in place leaves this one.
    A failed call's error result is held the same way, the platform's own for a server it did not reach among them.
    """

    content: list[mcp.types.ContentBlock] | None = None
    value: Any = None


def _hold_sent_answer(response: mcp.types.CallToolResult, value: Any) -> None:
    """Put the answer and the ``value`` returned for it into the holder the call brought, where it brought one."""
    holder: SentAnswer | None = current_extras().get(SENT_ANSWER)
    if holder is not None:
        holder.content = response.content
        holder.value = copy.deepcopy(value)


# -- Call wrapper -------------------------------------------------------------


async def _dispatch(
    config: TaiMCPConfig,
    transport: str,
    tool_name: str,
    arguments: dict[str, Any],
    mcp_client: FastMCPClient,
    connection: str | None,
):
    """Send the call once through the managed-credential seam, which handles an expired token inside it.

    A call after one that lost its session opens a fresh pooled one, or starts a command
    server's process anew (the lost one was evicted on disconnect).
    """
    if isinstance(config, CommandServerEntry):
        return await call_command_entry(config, tool_name, arguments, connection=connection)
    return await call_with_auth(config, transport, tool_name, arguments, mcp_client, connection=connection)


# A failure of one of these, or caused by one, never reached the tool.
_NEVER_REACHED: Final = (
    ClientRequestNotRunError,
    McpStartPending,
    CommandServerRefusedError,
    ConnectionRefusedByResolverError,
    ConnectorConnectionError,
)


def _note_what_is_known(exc: Exception) -> None:
    """Note whether the failed remote call ``exc`` reached its tool, unless the failure's owner has noted it."""
    if failure_state() is not None:
        return
    current: BaseException | None = exc
    while current is not None:
        if isinstance(current, _NEVER_REACHED):
            note_failure_state(FailureState.NEVER_REACHED)
            return
        current = current.__cause__
    note_failure_state(FailureState.NOT_KNOWN)


async def mcp_tool_call_wrapper(
    config: TaiMCPConfig,
    tool_name: str,
    tool_input_model: Any,
    tool_arguments: dict[str, Any],
    *,
    advertised_schema: ArgumentSchema,
    connection: str | None = None,
    wraps_result: bool = False,
):
    """Pre-flight, dispatch, and the call's span holding the wire arguments.

    ``tool_input_model`` is the kit's pydantic type for the tool's input schema
    (:func:`_build_input_model`). The span records the arguments with the caller's secret
    marks in place and each one ``advertised_schema``, the server's own input schema, marks a secret
    wrapped; the remote server receives them revealed.

    ``is_managed`` (immutable) gates every connector-wired branch.

    The ``FastMCPClient`` pool object is built here and handed to the callees;
    each ``call_with_auth`` opens its own per-config connection through it
    (``mcp_client.current(config=...)``), pooled per event-loop. A call with a refreshed token
    rotates the config (rotated Authorization) and so opens a distinct
    connection — there is no single stable config to pin at this level.

    ``connection`` is the id of the connection the call names, which the managed request acts as.

    ``wraps_result`` says the server advertised its output under the ``result`` wrapper
    (:func:`_wraps_result_envelope`): the returned value is then without it, the span's output as it came.
    A :class:`SentAnswer` among the call's extras is filled.
    """
    mcp_client = FastMCPClient()
    arguments, recorded = _build_input_value(tool_input_model, tool_name, tool_arguments)
    transport = entry_transport(config)
    check_managed_transport(config, transport)

    with _remote_call_span(tool_name, recorded, advertised_schema) as span:
        response = await _dispatch_to_result(config, transport, tool_name, arguments, mcp_client, connection)
        # An error response carries no usable output and is handed back unchanged.
        output = extract_tool_output(response)
        reported = extract_tool_error(response) if tool_has_error(response) else None
        if span is not None:
            if reported is None:
                span.update(output=output)
            else:
                span.update(level=MonitoringLevel.ERROR, status_message=reported)

    # The span enclosing this call is marked too (the extraction util is
    # framework-agnostic and does not touch monitoring).
    if reported is not None:
        get_monitoring().writer.update_current_span(level=MonitoringLevel.ERROR, status_message=reported)

    value = _unwrap_result_envelope(output) if wraps_result else output
    _hold_sent_answer(response, value)
    return value


@contextlib.contextmanager
def _remote_call_span(
    tool_name: str, arguments: dict[str, Any], advertised_schema: ArgumentSchema
) -> Iterator[Span | None]:
    """A TOOL span around one remote call, holding the arguments as sent on the wire, secrets wrapped.

    Opened only under an ambient trace (a rootless span would attach to no run);
    outside one it yields ``None``. A raised failure marks the span ERROR and
    propagates unchanged.
    """
    writer = get_monitoring().writer
    if writer.current_trace_id() is None:
        yield None
        return
    recorded = recorded_arguments(arguments, advertised_schema)
    with writer.start_span(name=f"mcp-call:{tool_name}", kind=SpanKind.TOOL, input_=recorded) as span:
        try:
            yield span
        except Exception as exc:
            span.update(level=MonitoringLevel.ERROR, status_message=error_text(exc))
            raise


async def _dispatch_to_result(
    config: TaiMCPConfig,
    transport: str,
    tool_name: str,
    arguments: dict[str, Any],
    mcp_client: FastMCPClient,
    connection: str | None,
):
    """Dispatch the call, typing every remote-call failure into a structured tool-error result.

    Whether a failed remote call reached its tool is noted for the attempt (:func:`_note_what_is_known`), and the
    health outcome recorded. A failure that is not the remote call's is re-raised.
    """
    try:
        response = await _dispatch(config, transport, tool_name, arguments, mcp_client, connection)
        mcp_health.record_success(config.title)
    except (
        ConnectorConnectionError,
        ConnectorAuthExpiredError,
        ConnectorInsufficientScopeError,
        ConnectionRefusedByResolverError,
    ) as exc:
        # A managed call blocked on user action — invalid_grant (reconnect),
        # refresh budget exhausted, a sign-in that had expired, an
        # entry refused its credential, or the server's scope challenge —
        # is surfaced as a structured connector-error result, not a raw exception,
        # so a client can offer a reconnect instead of showing generic error text.
        # It then flows through the caller's span-annotation + output path as any
        # tool error.
        _note_what_is_known(exc)
        response = managed_auth_error_result(exc)
    except (CommandServerRefusedError, McpStartPending) as exc:
        # The text is the caller's, and neither says the server is unhealthy.
        _note_what_is_known(exc)
        raise
    except ClientDisconnectedError as exc:
        # The raw fastmcp disconnect/connect text lands in this log line and the health
        # store's last_error, both operator surfaces, and never reaches the consumer.
        _note_what_is_known(exc)
        logger.error(
            "MCP call lost its connection — upstream unavailable (mcp='%s' tool='%s')",
            config.title,
            _log_safe(tool_name),
            exc_info=True,
        )
        mcp_health.record_failure(config.title, exc)
        response = upstream_mcp_unavailable_result(config)
    except McpDispatchError as exc:
        # The upstream was reached but the remote tool call did not yield a usable result
        # (classified at the single remote-call seam, :func:`with_managed_auth`). Record the
        # health failure against the ORIGINAL cause and surface the SAME structured tool-error
        # result the auth/unavailable paths produce, so no door sees a raw exception; the raw
        # text lands in this log line and the health store's last_error, both operator surfaces.
        # It then flows through the caller's span-annotation + output path as any tool error.
        _note_what_is_known(exc)
        cause = exc.__cause__ or exc
        logger.exception(
            "MCP dispatch failed — upstream error or invalid response (mcp='%s' tool='%s')",
            config.title,
            _log_safe(tool_name),
        )
        mcp_health.record_failure(config.title, cause)
        response = mcp_dispatch_failed_result(config, tool_name, error_kind(exc))
    except Exception as exc:
        # Anything that is NOT a remote-call failure — a local managed-auth misconfiguration (a
        # resolved empty token, a missing connector ref) or a force-refresh failure — is not masked
        # as a tool result: record the health failure and re-raise loudly. A cancellation
        # (asyncio.CancelledError) is a BaseException and is never caught here — it always propagates.
        mcp_health.record_failure(config.title, exc)
        raise
    return response


def mcp_tool_to_func(
    config: TaiMCPConfig,
    tool: mcp.Tool,
    name: str,
    module: str,
    schema_max_depth: int | None = None,
    connection_parameter: Parameter | None = None,
) -> Callable:
    """Build a callable wrapping ``tool`` that dispatches to the MCP server.

    The callable's signature matches ``tool``'s input schema, its root as open or closed as the
    schema's, and its docstring is the tool's description. A parameter takes a platform-marked
    secret value and sends its revealed value. The binding pass re-serves the server's ``title``, ``annotations`` and
    ``icons`` verbatim on the bound tool; the server's ``_meta`` and ``execution`` describe the
    server's own edge, never this one's, and are not re-served: a server key under this
    platform's ``_meta`` namespace would otherwise steer the platform's own tool facets, and this
    edge runs the bound tool as a plain call whatever task support the server declares.

    ``connection_parameter``, where given, is one more keyword the callable takes: the connection the
    call names, handed to the managed request and never sent to the server.
    """
    # Resolve the schema-depth bound once. The binding pass passes it in — resolved
    # OUTSIDE its per-tool skip guard, so a malformed TAI_MCP_SCHEMA_MAX_DEPTH fails
    # loudly as a config error rather than being caught per-tool and mis-logged as
    # every tool having an unusable schema. For a direct caller it is the one in force for the entry.
    depth = schema_max_depth if schema_max_depth is not None else entry_settings(config).schema_max_depth
    tool_name = tool.name
    tool_input_model = _build_input_model(tool, depth)
    advertised_schema = ArgumentSchema(tool.inputSchema)
    inner_output_schema = build_output_schema(tool)
    sig = _build_signature(
        input_root(tool_input_model, tool_name), inner_output_schema, depth, connection_parameter=connection_parameter
    )
    # The output schema forwarded above is unwrapped when the child auto-wrapped a
    # non-object return under ``result``; the runtime value must be unwrapped the
    # same way, so re-binding this tool onto THIS server's ``/mcp`` re-wraps it once
    # (schema and emitted ``structuredContent`` stay a single, consistent wrap).
    wraps_result = _wraps_result_envelope(tool.outputSchema or {})

    async def func_impl(**kwargs):
        connection = None if connection_parameter is None else kwargs.pop(connection_parameter.name, None)
        return await mcp_tool_call_wrapper(
            config,
            tool_name,
            tool_input_model,
            without_unset(kwargs),
            advertised_schema=advertised_schema,
            connection=connection,
            wraps_result=wraps_result,
        )

    safe_name = makefun_func_name(name)
    return create_function(
        func_signature=sig,
        # makefun's ``func_impl`` is annotated ``Callable[[Any], Any]`` but accepts
        # any callable, driven by ``func_signature``.
        func_impl=cast(Callable[[Any], Any], func_impl),
        func_name=safe_name,
        qualname=safe_name,
        module_name=module,
        # makefun's ``doc`` is annotated ``str`` but accepts ``None`` (its default).
        doc=cast(str, tool.description),
    )
