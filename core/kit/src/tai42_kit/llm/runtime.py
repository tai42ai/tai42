"""Helpers for building an LLM run's system prompt and validating its structured output."""

from typing import Any

from langchain_core.messages import SystemMessage
from pydantic import BaseModel

from tai42_kit.utils.data.json_schema_util import inject_int64_bounds, validate_against_json_schema


def build_system_message(
    system_message: str | None,
    system_content_kwargs: dict[str, Any] | None = None,
) -> SystemMessage | None:
    """Build the per-run system prompt as a ``SystemMessage``, or ``None`` for an empty one.

    With *system_content_kwargs* (e.g. the provider's prompt-caching breakpoint key) the
    content is a single structured text block carrying those keys; otherwise it is
    the plain string. Hand the result to the graph factory
    (``create_agent(system_prompt=...)``), never into the input messages — the
    system prompt is per-run configuration and must stay out of checkpointed
    thread state. With *system_content_kwargs* but no system message to carry them
    it raises.
    """
    if not system_message:
        if system_content_kwargs:
            raise ValueError("build_system_message got system_content_kwargs but no system message to carry them on")
        return None
    if system_content_kwargs:
        return SystemMessage(content=[{"type": "text", "text": system_message, **system_content_kwargs}])
    return SystemMessage(content=system_message)


def validate_structured_output(structured: Any, response_format: Any) -> Any:
    """Validate a produced structured output against the ``response_format`` that forced it.

    The produced value is first reduced to the JSON-native form the model actually
    produced: a pydantic instance (the shape the tool tier parses its bound model to)
    is dumped keeping ONLY the fields the model set — so an optional property the model
    omitted stays absent rather than surfacing as an explicit ``null``, and a
    ``datetime`` field becomes its ISO string — and under each field's alias, so a
    property whose authored name the bound model had to sanitize to a legal field name
    (a python keyword or builtin, a ``$``/``@``/``-`` key) reduces back to its AUTHORED
    key — while a value that is already a dict is used as-is. Then, by shape:

    * a pydantic model class → ``model_validate`` that produced form and return the
      validated instance (the model-omitted fields fall back to the class defaults);
    * a JSON-Schema ``dict`` → validate the produced form with the faithful
      draft-2020-12 validator — every constraint keyword enforced, plus the platform
      int64 range injected onto every integer-typed node — and return it, so a
      dict-authored schema always yields a plain ``dict`` whether the tool tier produced
      a pydantic instance or a raw dict;
    * anything else (e.g. a langchain union of models / response strategy) → the value
      is returned exactly as produced.

    The storage integer range is not checked here: the checkpoint serializer guard owns
    it (the native msgpack range ``[-2**63, 2**64-1]``) and names the offending path of a
    value outside it at the checkpoint write.

    A value that does not match raises loudly (``pydantic.ValidationError`` /
    :class:`~tai42_kit.utils.data.json_schema_util.JsonSchemaValidationError`) —
    never a silent pass-through of a non-conforming object.
    """
    emitted = (
        structured.model_dump(mode="json", exclude_unset=True, by_alias=True)
        if isinstance(structured, BaseModel)
        else structured
    )
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        return response_format.model_validate(emitted)
    if isinstance(response_format, dict):
        validate_against_json_schema(emitted, inject_int64_bounds(response_format))
        return emitted
    return structured
