"""The span attribute schema of every record, and the read-back of its producer metadata and trace-level attribution.

GenAI names are the OpenTelemetry GenAI semantic conventions as of
``opentelemetry-semantic-conventions`` 0.65b0 (incubating); chain and event payloads use
the OpenInference ``input.value`` / ``output.value`` names; everything platform-specific is
under ``tai42.``. Backend vocabulary is mapped by the deployment's collector, never here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import orjson
from tai42_contract.monitoring import PROMOTED_METADATA_KEYS, MonitoringError, SpanKind

# The record's neutral kind, always set.
SPAN_KIND = "tai42.span.kind"

GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_OPERATION_CHAT = "chat"
GEN_AI_OPERATION_EXECUTE_TOOL = "execute_tool"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_INPUT_MESSAGES = "gen_ai.input.messages"
GEN_AI_OUTPUT_MESSAGES = "gen_ai.output.messages"
GEN_AI_TOOL_CALL_ARGUMENTS = "gen_ai.tool.call.arguments"
GEN_AI_TOOL_CALL_RESULT = "gen_ai.tool.call.result"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"

INPUT_VALUE = "input.value"
OUTPUT_VALUE = "output.value"

MODEL_PARAMETERS = "tai42.model_parameters"
USAGE_TOTAL_TOKENS = "tai42.usage.total_tokens"
USAGE_COST_USD = "tai42.usage.cost_usd"
LEVEL = "tai42.level"
STATUS_MESSAGE = "tai42.status_message"
# Every non-promoted producer metadata key, as ONE JSON object.
METADATA = "tai42.metadata"

TRACE_NAME = "tai42.trace.name"
TRACE_TAGS = "tai42.trace.tags"
TRACE_METADATA = "tai42.trace.metadata"
RUN_VERSION = "tai42.run.version"
USER_ID = "user.id"
SESSION_ID = "session.id"

DEPLOYMENT_ENVIRONMENT_NAME = "deployment.environment.name"

_INPUT_ATTRIBUTE: dict[SpanKind, str] = {
    SpanKind.LLM: GEN_AI_INPUT_MESSAGES,
    SpanKind.TOOL: GEN_AI_TOOL_CALL_ARGUMENTS,
    SpanKind.CHAIN: INPUT_VALUE,
    SpanKind.EVENT: INPUT_VALUE,
}
_OUTPUT_ATTRIBUTE: dict[SpanKind, str] = {
    SpanKind.LLM: GEN_AI_OUTPUT_MESSAGES,
    SpanKind.TOOL: GEN_AI_TOOL_CALL_RESULT,
    SpanKind.CHAIN: OUTPUT_VALUE,
    SpanKind.EVENT: OUTPUT_VALUE,
}


def input_attribute(kind: SpanKind) -> str:
    """The attribute a record of ``kind`` carries its input in."""
    return _INPUT_ATTRIBUTE[kind]


def output_attribute(kind: SpanKind) -> str:
    """The attribute a record of ``kind`` carries its output in."""
    return _OUTPUT_ATTRIBUTE[kind]


def kind_attributes(kind: SpanKind, name: str) -> dict[str, str]:
    """The attributes every record of ``kind`` named ``name`` carries from its start."""
    attributes = {SPAN_KIND: kind.value}
    if kind is SpanKind.LLM:
        attributes[GEN_AI_OPERATION_NAME] = GEN_AI_OPERATION_CHAT
    elif kind is SpanKind.TOOL:
        attributes[GEN_AI_OPERATION_NAME] = GEN_AI_OPERATION_EXECUTE_TOOL
        attributes[GEN_AI_TOOL_NAME] = name
    return attributes


def _decoded(value: Any, name: str) -> Any:
    """An attribute value as JSON text decoded; a value a backend already decoded, as it is."""
    if not isinstance(value, str):
        return value
    try:
        return orjson.loads(value)
    except orjson.JSONDecodeError as exc:
        raise MonitoringError(f"undecodable {name} attribute") from exc


def _decoded_object(attributes: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    """The JSON object attribute ``name``; ``None`` when absent; anything but an object raises ``MonitoringError``."""
    value = attributes.get(name)
    if value is None:
        return None
    decoded = _decoded(value, name)
    if not isinstance(decoded, Mapping):
        raise MonitoringError(f"malformed {name} attribute")
    return decoded


def decode_producer_metadata(attributes: Mapping[str, Any]) -> dict[str, Any] | None:
    """The producer metadata a record was written with: the ``tai42.metadata`` object plus the promoted keys.

    ``tai42.metadata`` is read as JSON text or as the object a backend already decoded; ``None`` when the record
    carries no producer metadata. A value that does not decode, or decodes to anything but an object, raises
    ``MonitoringError``.
    """
    producer: dict[str, Any] = dict(_decoded_object(attributes, METADATA) or {})
    for key in PROMOTED_METADATA_KEYS:
        if key in attributes:
            producer[key] = attributes[key]
    return producer or None


def decode_trace_metadata(attributes: Mapping[str, Any]) -> dict[str, Any] | None:
    """The run's attribution metadata a record carries: the ``tai42.trace.metadata`` object.

    Read as JSON text or as the object a backend already decoded; ``None`` when absent. A value that does not
    decode, or decodes to anything but an object, raises ``MonitoringError``.
    """
    metadata = _decoded_object(attributes, TRACE_METADATA)
    return None if metadata is None else dict(metadata)


def decode_trace_tags(attributes: Mapping[str, Any]) -> list[str]:
    """The run's attribution tags a record carries: the ``tai42.trace.tags`` list; ``[]`` when absent.

    A value that does not decode, or decodes to anything but a list, raises ``MonitoringError``.
    """
    value = attributes.get(TRACE_TAGS)
    if value is None:
        return []
    tags = _decoded(value, TRACE_TAGS)
    if not isinstance(tags, list):
        raise MonitoringError(f"malformed {TRACE_TAGS} attribute")
    return tags
