"""Capability-negotiated structured-output planning.

One decision, made once per compiled run at the seam where the model object is
known, from four generic inputs: the model's declared capabilities (``llm.profile``,
provider-populated), the provider binding the kit can make
(:func:`~tai42_kit.llm.models.supports_native_structured_output`), whether that binding
would make the tools the run binds strict
(:func:`~tai42_kit.llm.models.native_binding_makes_tools_strict`), and whether the
schema the provider receives is representable by that provider's native grammar
(:func:`~tai42_kit.llm.models.native_representability_reason_for_provider` — judged per
provider over the shape :func:`~tai42_kit.llm.models.shape_native_schema` produced).

* ``native`` — the model declares native structured output, the kit has a binding
  for the provider that leaves the run's tools as declared, and the schema is representable.
  Grammar-enforced; the one path a model that refuses forced tool calls offers.
* ``tool`` — the second tier: tool-calling over the authored schema, taken when
  the model declares no native structured output (or the schema is not representable, or
  the kit has no native binding, or that binding would make the run's tools strict) and the
  model allows forced tool choice.
* neither — refused loudly at compile with :class:`StructuredOutputUnsupportedError`,
  naming both missing capabilities, before any model call.

This module owns the plan, the capability logic, the schema preparation and the rule that a
JSON-Schema ``response_format`` holds the JSON Schema rules, has ``$ref``s the library can inline and
carries the titles its structured-output names come from; it builds no LangChain strategy object
(:mod:`tai42_kit.llm.structured_rail` binds the plan), so it stays free of the agent framework.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import count
from typing import Any, Literal, TypeGuard

from langchain_core.language_models import BaseChatModel
from langchain_core.utils.json_schema import dereference_refs
from pydantic import BaseModel, create_model
from tai42_contract.tools import TOOL_NAME_MAX_LEN

from tai42_kit.llm.model_label import model_label
from tai42_kit.llm.models import (
    native_binding_makes_tools_strict,
    native_representability_reason_for_provider,
    shape_native_schema,
    supports_native_structured_output,
)
from tai42_kit.utils.data.json_schema_util import InvalidJsonSchemaError, check_json_schema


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

    ``mode`` selects native vs tool. ``name`` is the structured-output name the provider is sent:
    the schema title / class name as :func:`sent_name` gives it. ``provider`` is the resolved LLM
    provider (for the native bind kwargs). ``provider_schema`` is the shape the provider receives (native mode only):
    the authored schema verbatim where the provider binds it directly, otherwise the
    minimally-adapted native form. ``validation_schema`` is the ORIGINAL authored dict or pydantic
    class — what every door keeps validating produced output against, unchanged.
    ``tool_schema`` is what the tool tier binds: the authored dict with its local ``$ref``s
    dereferenced and its tools' names sent as :func:`sent_name` gives them, or the authored
    pydantic class (tool mode only).
    """

    mode: Literal["native", "tool"]
    name: str
    provider: str
    validation_schema: Any
    provider_schema: dict[str, Any] | None = None
    tool_schema: dict[str, Any] | type[BaseModel] | None = None


class InvalidResponseFormatError(ValueError):
    """A JSON-Schema ``response_format`` the kit refuses.

    It breaks the JSON Schema rules, holds ``$ref``s the library cannot inline, lacks a title a
    structured-output name is taken from, or has a top level the tool tier cannot bind.
    """


_UNINLINABLE_REFS = (
    "response_format: its $refs cannot be inlined: write each as a path of plain names from the root, "
    "such as #/$defs/Item, use $ref as no property's name and no key of a value, and keep their chain short"
)


_UNSENDABLE = re.compile(r"[^A-Za-z0-9_-]")


def sent_name(title: str) -> str:
    """The structured-output name a provider is sent for ``title``.

    Every provider takes ASCII letters, digits, ``_`` and ``-``; any other character becomes ``_``,
    and the name is cut to the length of a bound tool name.
    """
    return _UNSENDABLE.sub("_", title)[:TOOL_NAME_MAX_LEN]


def _sent_names(titles: list[str]) -> list[str]:
    """The name each of a union's ``titles`` is sent under, in order.

    A changed name another variant already has ends with its variant's place, or the first number after it that
    makes a name no variant has.
    """
    taken = {title for title in titles if sent_name(title) == title}
    names = []
    for index, title in enumerate(titles):
        name = sent_name(title)
        if name != title and name in taken:
            numbered = (name[: TOOL_NAME_MAX_LEN - len(end)] + end for end in (f"_{n}" for n in count(index)))
            name = next(candidate for candidate in numbered if candidate not in taken)
        taken.add(name)
        names.append(name)
    return names


def _is_title(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _is_union_node(node: Any) -> bool:
    """A dict the leaf walk descends into: one holding ``oneOf`` that is no object schema."""
    return isinstance(node, dict) and "oneOf" in node and not _is_object_schema(node)


def _one_of_leaves(node: Any) -> list[Any]:
    """Every leaf of ``node``, in order, whether the tool tier binds it or not.

    A union node is walked into its ``oneOf`` variants; any other node, an object schema carrying
    a ``oneOf`` among them, is one leaf.
    """
    if not _is_union_node(node):
        return [node]
    return [leaf for variant in node["oneOf"] for leaf in _one_of_leaves(variant)]


def resolved_response_format(response_format: dict[str, Any]) -> dict[str, Any]:
    """A JSON-Schema ``response_format`` with every ``$ref`` inlined by the library's resolver.

    This is the shape the tool tier binds and the title rule reads. A dict that breaks the JSON
    Schema rules (:func:`check_json_schema`: every ``$ref`` a string resolving inside it) raises
    :class:`InvalidResponseFormatError` with ``response_format: `` and the check's text; one the
    check admits and the resolver cannot inline raises it with the kit's one text, whatever the
    resolver raised.
    """
    try:
        check_json_schema(response_format)
    except InvalidJsonSchemaError as failure:
        raise InvalidResponseFormatError(f"response_format: {failure}") from failure
    try:
        return dereference_refs(response_format)
    except Exception as failure:
        raise InvalidResponseFormatError(_UNINLINABLE_REFS) from failure


def response_format_title(resolved: dict[str, Any]) -> str:
    """The structured-output name of a resolved JSON-Schema ``response_format``: its top-level ``title``.

    ``resolved`` is :func:`resolved_response_format`'s result. Each leaf the tool tier would bind
    names its tool, so each needs its own title too; an object schema carrying a ``oneOf`` is one
    leaf, named by its own title. A missing or blank one raises :class:`InvalidResponseFormatError`,
    a variant named by its 0-based place among the leaves.
    """
    title = resolved.get("title")
    if not _is_title(title):
        raise InvalidResponseFormatError("response_format needs a top-level title")
    for index, variant in enumerate(_one_of_leaves(resolved)):
        if not (isinstance(variant, dict) and _is_title(variant.get("title"))):
            raise InvalidResponseFormatError(f"response_format oneOf variant {index} needs a non-empty title")
    return title


def _read_response_format(
    response_format: Any,
) -> tuple[dict[str, Any], str, Any, dict[str, Any] | type[BaseModel]]:
    """``(json_schema_dict, name, validation_schema, tool_source)`` for a dict or pydantic class.

    A JSON-Schema dict validates against itself and is resolved once: the title rule reads the
    resolved shape and the tool tier binds it. A pydantic ``BaseModel`` class validates against
    the class (``validate_structured_output`` re-inflates the parsed dict) and binds itself, while
    its JSON schema drives the native representability check.
    """
    if isinstance(response_format, dict):
        resolved = resolved_response_format(response_format)
        return response_format, response_format_title(resolved), response_format, resolved
    if isinstance(response_format, type) and issubclass(response_format, BaseModel):
        return response_format.model_json_schema(), response_format.__name__, response_format, response_format
    raise TypeError(
        f"response_format must be a JSON-Schema dict or a pydantic BaseModel class, got {type(response_format)!r}"
    )


def _tool_schema(tool_source: dict[str, Any] | type[BaseModel], name: str) -> dict[str, Any] | type[BaseModel]:
    """What the tool tier binds for ``tool_source`` titled ``name``, each tool under the name it is sent by.

    A dict arrives with its ``$ref``s resolved, so a root ``$ref`` is judged by the schema it names.
    The names and the ``oneOf`` fan-out are presentation only: validation stays against the authored schema.
    """
    if not isinstance(tool_source, dict):
        sent = sent_name(name)
        return tool_source if sent == name else create_model(sent, __base__=tool_source, __doc__=tool_source.__doc__)
    union = "oneOf" if _is_union_node(tool_source) else "anyOf"
    if union not in tool_source or _is_object_schema(tool_source):
        kind = _unbound_kind(tool_source, as_variant=False)
        if kind is not None:
            raise _untiered_top_level(name, kind)
        return {**tool_source, "title": sent_name(name)}
    leaves = _one_of_leaves({"oneOf": tool_source[union]})
    _refuse_unbound_leaves(name, union, leaves)
    names = _sent_names(
        [leaf["title"] if _is_title(leaf.get("title")) else f"{name}_any{index}" for index, leaf in enumerate(leaves)]
    )
    return {
        **{key: value for key, value in tool_source.items() if key != union},
        "title": sent_name(name),
        "oneOf": [{**leaf, "title": sent} for leaf, sent in zip(leaves, names, strict=True)],
    }


def _is_object_schema(node: Any) -> bool:
    return isinstance(node, dict) and (node.get("type") == "object" or "properties" in node)


def _refuse_unbound_leaves(name: str, union: str, leaves: list[Any]) -> None:
    for index, leaf in enumerate(leaves):
        kind = _unbound_kind(leaf, as_variant=True)
        if kind is not None:
            raise _untiered_top_level(name, f"{union} whose variant {index} is {kind}")


def _unbound_kind(node: Any, *, as_variant: bool) -> str | None:
    """``None`` where the tool tier binds ``node`` as one tool, else the kind it refuses it as.

    The one tool is an object schema carrying no ``oneOf``. The kind is worded to follow a
    variant's "is" (``of type string``) when ``as_variant``, else as a noun (``string``).
    """
    if isinstance(node, bool):
        return "true" if node else "false"
    if _is_object_schema(node):
        if "oneOf" not in node:
            return None
        return "an object schema carrying a oneOf" if as_variant else "object schema carrying a oneOf"
    if "type" in node:
        return f"of type {node['type']}" if as_variant else f"{node['type']}"
    return "a schema without a type" if as_variant else "schema without a type"


def _untiered_top_level(name: str, kind: str) -> InvalidResponseFormatError:
    return InvalidResponseFormatError(
        f"response_format {name!r}: the tool tier binds an object schema or a oneOf/anyOf of object schemas; "
        f"got a top-level {kind}"
    )


def plan_structured_output(
    llm: BaseChatModel, provider: str, response_format: Any, *, binds_tools: bool
) -> StructuredOutputPlan:
    """Resolve the structured-output plan for ``llm``/``provider`` and the authored ``response_format``.

    Native-first: when the model declares native structured output, the kit has a
    binding for the provider and the schema is representable, the native grammar is
    used. With ``binds_tools``, the run binds tools of its own, and a native binding that
    would make them strict is not taken. Otherwise the tool tier is taken when the model
    allows forced tool choice.
    A model with neither capability raises :class:`StructuredOutputUnsupportedError`.
    """
    schema_dict, name, validation_schema, tool_source = _read_response_format(response_format)

    profile = getattr(llm, "profile", None) or {}
    native_declared = profile.get("structured_output") is True
    # Probe the provider binding only when the model declares native output: an unknown
    # provider raises loudly there, which should not fire for a model that would take the
    # tool tier regardless of its provider.
    native_bindable = native_declared and supports_native_structured_output(provider)
    makes_strict = binds_tools and native_bindable and native_binding_makes_tools_strict(provider, llm)
    forced_allowed = profile.get("tool_choice") is not False  # absent == unknown == allowed

    shaped_schema: dict[str, Any] | None = None
    nonrepresentable_reason: str | None = None
    if native_bindable and not makes_strict:
        shaped_schema = shape_native_schema(provider, schema_dict)
        nonrepresentable_reason = native_representability_reason_for_provider(provider, shaped_schema)

    if shaped_schema is not None and nonrepresentable_reason is None:
        return StructuredOutputPlan(
            mode="native",
            name=sent_name(name),
            provider=provider,
            validation_schema=validation_schema,
            provider_schema=shaped_schema,
        )

    if forced_allowed:
        return StructuredOutputPlan(
            mode="tool",
            name=sent_name(name),
            provider=provider,
            validation_schema=validation_schema,
            tool_schema=_tool_schema(tool_source, name),
        )

    if not native_declared:
        native_reason = "it declares no native structured output"
    elif not native_bindable:
        native_reason = "the platform has no native binding for its provider"
    elif makes_strict:
        native_reason = "its native binding would make the call's tools strict"
    else:
        native_reason = "its schema is not natively representable"
        if nonrepresentable_reason is not None:
            native_reason += f": {nonrepresentable_reason}"
    reasons = [native_reason, "and it refuses forced tool choice"]
    raise StructuredOutputUnsupportedError(model=model_label(llm), provider=provider, reasons=reasons)
