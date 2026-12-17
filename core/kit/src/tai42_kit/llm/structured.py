"""Capability-negotiated structured-output planning.

One decision, made once per compiled run at the seam where the model object is
known, from three generic inputs: the model's declared capabilities (``llm.profile``,
provider-populated), the provider binding the kit can make
(:func:`~tai42_kit.llm.models.supports_native_structured_output`), and whether the
schema the provider receives is representable by that provider's native grammar
(:func:`~tai42_kit.llm.models.native_representability_reason_for_provider` — judged per
provider over the shape :func:`~tai42_kit.llm.models.shape_native_schema` produced).

* ``native`` — the model declares native structured output, the kit has a binding
  for the provider, and the schema is representable. Grammar-enforced; the one path a
  model that refuses forced tool calls offers.
* ``tool`` — the second tier: tool-calling over the authored schema, taken when
  the model declares no native structured output (or the schema is not representable, or
  the kit has no native binding) and the model allows forced tool choice.
* neither — refused loudly at compile with :class:`StructuredOutputUnsupportedError`,
  naming both missing capabilities, before any model call.

This module owns the plan, the capability logic, the schema preparation and the rule that a
JSON-Schema ``response_format`` carries the titles its structured-output names come from; it
builds no LangChain strategy object (:mod:`tai42_kit.llm.structured_rail` binds the plan), so it
stays free of the agent framework.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, TypeGuard

from langchain_core.language_models import BaseChatModel
from langchain_core.utils.json_schema import dereference_refs
from pydantic import BaseModel

from tai42_kit.llm.model_label import model_label
from tai42_kit.llm.models import (
    native_representability_reason_for_provider,
    shape_native_schema,
    supports_native_structured_output,
)


class StructuredOutputUnsupportedError(Exception):
    """A model offers neither a native structured-output grammar nor forced tool choice.

    Raised at compile, before any model call, naming the model, the provider and both
    missing capabilities — never a silent free-text answer when the caller asked for a
    structured object.
    """

    def __init__(self, *, model: str, provider: str, reasons: list[str]) -> None:
        """Carry the model label, provider and the capability reasons the model is refused for."""
        self.model = model
        self.provider = provider
        self.reasons = reasons
        super().__init__(
            f"model {model!r} (provider {provider!r}) cannot produce the requested structured output: "
            + "; ".join(reasons)
        )


@dataclass(frozen=True)
class StructuredOutputPlan:
    """The resolved structured-output plan for one compiled run.

    ``mode`` selects native vs tool. ``name`` is the schema title / class name (the
    structured-output name). ``provider`` is the resolved LLM provider (for the native
    bind kwargs). ``provider_schema`` is the shape the provider receives (native mode only):
    the authored schema verbatim where the provider binds it directly, otherwise the
    minimally-adapted native form. ``validation_schema`` is the ORIGINAL authored dict or pydantic
    class — what every door keeps validating produced output against, unchanged.
    ``tool_schema`` is what the tool tier binds: the authored dict with its local ``$ref``s
    dereferenced, or the authored pydantic class (tool mode only).
    """

    mode: Literal["native", "tool"]
    name: str
    provider: str
    validation_schema: Any
    provider_schema: dict[str, Any] | None = None
    tool_schema: dict[str, Any] | type[BaseModel] | None = None


class UntitledResponseFormatError(ValueError):
    """A JSON-Schema ``response_format`` lacks a title a structured-output name is taken from."""


def _is_title(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _local_target(root: dict[str, Any], ref: str) -> Any:
    """What the local ``ref`` (``#/…``) points at in ``root``, or ``None`` where it points at nothing."""
    target: Any = root
    for segment in ref.removeprefix("#").split("/")[1:]:
        key = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict):
            target = target.get(key)
        elif isinstance(target, list) and key.isdigit() and int(key) < len(target):
            target = target[int(key)]
        else:
            return None
    return target


def _resolved(root: dict[str, Any], node: Any, walking: frozenset[str] = frozenset()) -> tuple[Any, frozenset[str]]:
    """``node`` with its own local ``$ref`` chain followed, its sibling keys kept over the target's.

    Also returns ``walking``, the refs the walk to ``node`` followed, with the chain's own added.
    Only the node itself is resolved, never what it holds; a ref that is not local, points at
    nothing that is an object, or is one ``walking`` holds leaves the node as it stands.
    """
    while isinstance(node, dict) and isinstance(ref := node.get("$ref"), str) and ref.startswith("#"):
        target = _local_target(root, ref)
        if ref in walking or not isinstance(target, dict):
            break
        walking |= {ref}
        node = {**target, **{key: value for key, value in node.items() if key != "$ref"}}
    return node, walking


def _one_of_leaves(root: dict[str, Any], node: dict[str, Any], walking: frozenset[str]) -> list[Any]:
    """The leaf variants of ``node``'s ``oneOf``, each resolved and a nested ``oneOf`` walked into, in order.

    ``walking`` holds the refs followed to reach ``node``; a variant that refers back to one of them
    is a leaf as it stands.
    """
    leaves: list[Any] = []
    for variant in node.get("oneOf", []):
        resolved, through = _resolved(root, variant, walking)
        if isinstance(resolved, dict) and "oneOf" in resolved:
            leaves.extend(_one_of_leaves(root, resolved, through))
        else:
            leaves.append(resolved)
    return leaves


def response_format_title(response_format: dict[str, Any]) -> str:
    """The structured-output name of a JSON-Schema ``response_format``: its top-level ``title``.

    The title is read with a root ``$ref`` resolved. Each ``oneOf`` leaf variant names the tool
    the tool tier binds for it, so each needs its own title too. A missing or blank one raises
    :class:`UntitledResponseFormatError`, a variant named by its 0-based place among the leaves.
    """
    root, walking = _resolved(response_format, response_format)
    title = root.get("title")
    if not _is_title(title):
        raise UntitledResponseFormatError("response_format needs a top-level title")
    for index, variant in enumerate(_one_of_leaves(response_format, root, walking)):
        if not (isinstance(variant, dict) and _is_title(variant.get("title"))):
            raise UntitledResponseFormatError(f"response_format oneOf variant {index} needs a non-empty title")
    return title


def _schema_dict_and_name(response_format: Any) -> tuple[dict[str, Any], str, Any]:
    """The authored ``(json_schema_dict, name, validation_schema)`` for a dict or pydantic class.

    A JSON-Schema dict validates against itself; a pydantic ``BaseModel`` class
    validates against the class (``validate_structured_output`` re-inflates the parsed
    dict) while its JSON schema drives the native representability check.
    """
    if isinstance(response_format, dict):
        return response_format, response_format_title(response_format), response_format
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        return response_format.model_json_schema(), response_format.__name__, response_format
    raise TypeError(
        f"response_format must be a JSON-Schema dict or a pydantic BaseModel class, got {type(response_format)!r}"
    )


def _tool_schema(response_format: dict[str, Any] | type[BaseModel], name: str) -> dict[str, Any] | type[BaseModel]:
    """What the tool tier binds for the authored ``response_format`` named ``name``.

    A pydantic class binds itself. A dict binds dereferenced (the shape the graph door sends
    anyway), and its top level is judged after dereferencing, so a root ``$ref`` into
    ``$defs`` (what a self-referencing pydantic model's JSON schema carries) is judged by the
    schema it names: a top-level object as authored, a top-level ``oneOf`` of objects as
    authored (one tool per variant), a top-level ``anyOf`` presented as a ``oneOf`` fan-out
    whose untitled variants are named ``<name>_any<i>`` (presentation only: validation stays
    against the authored ``anyOf``). Any other top level is refused with ``ValueError``.
    """
    if not isinstance(response_format, dict):
        return response_format
    resolved = dereference_refs(response_format)
    if resolved.get("type") == "object" or "properties" in resolved or "oneOf" in resolved:
        return resolved
    if "anyOf" in resolved:
        variants = [
            {**variant, "title": variant.get("title") or f"{name}_any{index}"}
            for index, variant in enumerate(resolved["anyOf"])
        ]
        fan_out = {key: value for key, value in resolved.items() if key != "anyOf"}
        return {**fan_out, "title": name, "oneOf": variants}
    kind = resolved.get("type", "schema without a type")
    raise ValueError(
        f"response_format {name!r}: the tool tier binds an object schema or a oneOf/anyOf of object schemas; "
        f"got a top-level {kind}"
    )


def plan_structured_output(llm: BaseChatModel, provider: str, response_format: Any) -> StructuredOutputPlan:
    """Resolve the structured-output plan for ``llm``/``provider`` and the authored ``response_format``.

    Native-first: when the model declares native structured output, the kit has a
    binding for the provider and the schema is representable, the native grammar is
    used. Otherwise the tool tier is taken when the model allows forced tool choice.
    A model with neither capability raises :class:`StructuredOutputUnsupportedError`.
    """
    schema_dict, name, validation_schema = _schema_dict_and_name(response_format)

    profile = getattr(llm, "profile", None) or {}
    native_declared = profile.get("structured_output") is True
    # Probe the provider binding only when the model declares native output: an unknown
    # provider raises loudly there, which should not fire for a model that would take the
    # tool tier regardless of its provider.
    native_bindable = native_declared and supports_native_structured_output(provider)
    forced_allowed = profile.get("tool_choice") is not False  # absent == unknown == allowed

    shaped_schema: dict[str, Any] | None = None
    nonrepresentable_reason: str | None = None
    if native_declared and native_bindable:
        shaped_schema = shape_native_schema(provider, schema_dict)
        nonrepresentable_reason = native_representability_reason_for_provider(provider, shaped_schema)

    if native_declared and native_bindable and nonrepresentable_reason is None:
        return StructuredOutputPlan(
            mode="native",
            name=name,
            provider=provider,
            validation_schema=validation_schema,
            provider_schema=shaped_schema,
        )

    if forced_allowed:
        return StructuredOutputPlan(
            mode="tool",
            name=name,
            provider=provider,
            validation_schema=validation_schema,
            tool_schema=_tool_schema(validation_schema, name),
        )

    if not native_declared:
        native_reason = "it declares no native structured output"
    elif not native_bindable:
        native_reason = "the platform has no native binding for its provider"
    else:
        native_reason = "its schema is not natively representable"
        if nonrepresentable_reason is not None:
            native_reason += f": {nonrepresentable_reason}"
    reasons = [native_reason, "and it refuses forced tool choice"]
    raise StructuredOutputUnsupportedError(model=model_label(llm), provider=provider, reasons=reasons)
