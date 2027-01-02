"""The preset bind kernel — the single point every preset builds its live tool through.

``preset_bind`` transforms a base tool into a new named
:class:`~tai42_skeleton.tools.binding.preset_tool.PresetTool`: each ``fixed_kwargs`` key is baked as a HIDDEN, FIXED
constant (``ArgTransform(hide=True, default=<value>)`` — removed from the exposed
input schema, and a caller that passes it is rejected; it cannot be overridden at
runtime — with ONE exception: when a preset has ``input_schema`` support and bakes
the base tool's PAYLOAD ARG itself, that baked dict is not an absolute constant but a
set of DEFAULTS the caller's validated object deep-merges over, caller-wins-per-key
(:func:`deep_merge`); every OTHER baked kwarg stays an absolute hidden constant),
while the REMAINING arguments keep the base tool's real typed schema
(names, types, descriptions), NOT one opaque ``params`` blob. The preset's
``description`` is set on the transformed tool, so a bind re-applies it from the
stored body every time. A preset's display identity is its own name and description:
it serves none of its base's ``title``, ``annotations.title`` or ``icons``. Its
behaviour hints are its base's (:func:`_hints_of`): a preset calls the base body with
some arguments fixed, and a hint describes that body. A preset carries NO native tags —
grouping is the tool_meta overlay's job.

Bake through the PROGRAMMATIC ``transform_args`` path (whose ``default`` accepts
any value, incl. dict/list) rather than a declarative scalar-only path, so a
non-scalar baked value is preserved.

A ``fixed_kwargs`` scalar leaf written ``!ENV ${VAR[:default]}`` is a secret
REFERENCE, not a stored credential: :func:`resolve_secret_refs` materialises it
from the process environment here, baking the resolved value while the store keeps
only the marker. A present var resolves to a ``SecretValue`` so a value that reaches
a recording door is masked;
:func:`~tai42_skeleton.tools.binding.secret_arguments.reveal_for_validation` then reveals a value sitting
under a TYPED string leaf of the base tool's schema (a ``token: str``, a ``list[str]``
element, a typed model field, a ``dict[str, str]`` value) to its plain form so it
passes the base tool's pydantic argument validation, while a value under a PERMISSIVE
leaf (``Any`` / ``object``) stays wrapped.

An ``input_map`` (a jq program, which requires an ``input_schema``) turns the caller's
validated object into the base tool's arguments; ``$fixed`` reads the preset's fixed kwargs
as stored, ``$converted`` what the caller's files were converted to, each under its reference
as the caller wrote it, and the fixed kwargs are merged over the mapped arguments, never
overridden by them (:func:`merge_fixed`).

A preset's OUTPUT STAGE is its ``output_map`` (a jq program over the base's result) then
its ``output_schema`` (an object JSON Schema the stage's result must match), applied to
the run's value of every result that is neither a park nor an error
(:func:`~tai42_skeleton.tools.binding.in_process_run.in_process_answer`). The preset advertises the authored
``output_schema`` when one is set, nothing when an ``output_map`` reshapes the result without one,
and the base's own schema otherwise.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any, cast

from fastmcp.exceptions import ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.tools import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import ArgTransform
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import PresetOutputStage
from tai42_contract.secrets import unwrap_secrets
from tai42_contract.template import TemplatedText
from tai42_kit.presets import PresetGoneError, preset_owner
from tai42_kit.utils.data import JqProgramError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_first
from tai42_kit.utils.data.json_schema_util import (
    JsonSchemaValidationError,
    validate_against_json_schema,
)
from tai42_kit.utils.render import resolve_schema_body

from tai42_skeleton.presets.maps import resolve_preset_maps
from tai42_skeleton.presets.owner_view import texts_owner
from tai42_skeleton.presets.secret_refs import resolve_secret_refs
from tai42_skeleton.tools.binding.preset_tool import AuthoredArguments, PresetTool, fixed_value_copy
from tai42_skeleton.tools.binding.secret_arguments import reveal_for_validation, secret_accepting_keys
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

if TYPE_CHECKING:
    from mcp.types import ToolAnnotations
    from tai42_contract.app import TaiApp

logger = logging.getLogger(__name__)


async def preset_bind(
    app: TaiApp,
    base_tool: str,
    fixed_kwargs: dict[str, Any],
    *,
    name: str,
    description: str = "",
    output_schema: TemplatedText | dict[str, Any] | None = None,
    input_schema: TemplatedText | dict[str, Any] | None = None,
    input_map: TemplatedText | str | None = None,
    output_map: TemplatedText | str | None = None,
    conversions: list[ConversionLine] | None = None,
) -> PresetTool:
    """Return a FastMCP tool transform of ``base_tool`` as the new named tool ``name``.

    Resolves the base ``Tool`` object (``app.tools.get_tool`` — hence async), then
    builds the transform in one call. Each ``fixed_kwargs`` key becomes a hidden,
    fixed constant; the remaining arguments keep the base tool's typed schema. A key the base tool
    does not take is refused first, whatever the preset authors. An
    ``input_map`` builds the arguments from the caller's object validated against the
    authored ``input_schema`` (:func:`_mapped_arguments`). Without one, an ``input_schema``
    makes the exposed tool advertise the AUTHORED schema as its own input contract and routes
    the caller's validated object into the base tool's ``payload_arg`` (the base tool must have
    registered ``PresetInputSchemaSupport``; without it this is a loud error — the mechanism
    carries no base-tool knowledge). The tool holds the preset's ``conversions``. The output stage is
    described in the module docstring.

    Each schema and map is a ``TemplatedText`` union: this bind is the single point every
    preset builds its live tool through (the live rehydrate/reload AND the save-time dry-run
    bake), so it is where a by-id body is RESOLVED before use. An unfetchable stored id, a
    schema body that does not render to a JSON-object schema, a map the jq compile check refuses and
    an input map without an input schema fail LOUDLY here, so a bad body is a 400 at the
    save's dry-run bake, never a live tool bound on it. The bodies are the preset's owner's
    (:func:`~tai42_skeleton.presets.owner_view.texts_owner`): rendered with that principal's right, the
    maps composed in its view of the jq library.
    """
    base = await app.tools.get_tool(base_tool)
    _refuse_unknown_names(fixed_kwargs, base)
    owner = texts_owner(name)
    output_schema = await resolve_schema_body(f"preset {name!r} output_schema", output_schema, holder=owner)
    input_schema = await resolve_schema_body(f"preset {name!r} input_schema", input_schema, holder=owner)
    input_map_text, output_map_text = await resolve_preset_maps(
        name, input_map, output_map, has_input_schema=input_schema is not None, owner=owner
    )
    # ``$fixed`` reads the fixed kwargs as stored: a secret reference stays its marker text.
    stored_fixed = copy.deepcopy(fixed_kwargs) if input_map_text is not None else {}
    # Materialise every ``!ENV ${VAR}`` secret reference from the process environment
    # once, here at the shared chokepoint, so every bind path bakes the resolved value —
    # a present var wrapped in ``SecretValue`` — while the STORE body keeps the marker
    # verbatim. An absent required var raises loudly (a 400 at the save dry-run, a
    # quarantine at rehydrate).
    fixed_kwargs = resolve_secret_refs(fixed_kwargs)
    # Reveal a resolved reference sitting under a TYPED string leaf of the base tool's
    # schema — a top-level ``token: str``, a ``list[str]`` element, a typed model field,
    # a ``dict[str, str]`` value — so it survives the base tool's pydantic argument
    # validation and reaches the tool body; a reference under a PERMISSIVE leaf (``Any``
    # / ``object``) stays wrapped so a value that reaches a recording door is masked, and so
    # does one for a parameter the base tool marks as taking the wrapper itself.
    # A base with no Python function behind it declares no marked parameter.
    accepting = secret_accepting_keys(base.fn, fixed_kwargs) if isinstance(base, FunctionTool) else frozenset()
    fixed_kwargs = reveal_for_validation(fixed_kwargs, base.parameters, accepting=accepting)

    stage: PresetOutputStage | None = None
    if output_map_text is not None or output_schema is not None:
        stage = PresetOutputStage(preset=name, output_map=output_map_text, output_schema=output_schema)
    if output_schema is not None:
        advertised_output_schema = output_schema
    elif output_map_text is not None:
        advertised_output_schema = None
    else:
        advertised_output_schema = base.output_schema

    authored: tuple[dict[str, Any], AuthoredArguments] | None = None
    if input_map_text is not None:
        if input_schema is None:
            raise AssertionError("resolve_preset_maps refuses an input map without an input schema")
        authored = input_schema, _mapped_arguments(fixed_kwargs, stored_fixed, name, input_schema, input_map_text)
    elif input_schema is not None:
        support = app.presets.input_schema_support(base_tool)
        if support is None:
            raise ValueError(
                f"base tool {base_tool!r} does not accept a preset input_schema "
                "(no PresetInputSchemaSupport is registered for it)"
            )
        authored = input_schema, _payload_arguments(fixed_kwargs, name, input_schema, support.payload_arg)

    return _preset_tool(
        base,
        name=name,
        description=description,
        hidden_constants=fixed_kwargs if authored is None else {},
        authored=authored,
        maps_input=input_map_text is not None,
        output_schema=advertised_output_schema,
        stage=stage,
        conversions=conversions or [],
    )


def _refuse_unknown_names(fixed_names: Collection[str], base: Tool) -> None:
    """Refuse the ``fixed_names`` that are no argument of ``base``."""
    arguments = base.parameters.get("properties", {})
    unknown = sorted(name for name in fixed_names if name not in arguments)
    if unknown:
        raise ValueError(
            f"fixed_kwargs names no argument of base tool {base.name!r}: {', '.join(unknown)} "
            f"(it takes: {', '.join(sorted(arguments)) or 'none'})"
        )


def _hints_of(base: Tool) -> ToolAnnotations | None:
    """The behaviour hints a preset over ``base`` serves: the base's annotations without their display title.

    ``None`` when the base declares none.
    """
    if base.annotations is None:
        return None
    return base.annotations.model_copy(update={"title": None})


def _preset_tool(
    base: Tool,
    *,
    name: str,
    description: str,
    hidden_constants: dict[str, Any],
    authored: tuple[dict[str, Any], AuthoredArguments] | None,
    maps_input: bool,
    output_schema: dict[str, Any] | None,
    stage: PresetOutputStage | None,
    conversions: list[ConversionLine],
) -> PresetTool:
    """The live tool of a preset over ``base``.

    ``authored`` is the authored input schema with what makes the base's arguments of an object it admits; without
    one the preset takes the base's own arguments but its ``hidden_constants``. ``maps_input`` says whether an input
    map makes them.
    """
    tool = cast(
        PresetTool,
        PresetTool.from_tool(
            base,
            name=name,
            description=description,
            title=None,
            annotations=_hints_of(base),
            transform_args={key: ArgTransform(hide=True, default=value) for key, value in hidden_constants.items()},
            output_schema=output_schema,
        ),
    )
    tool.maps_input = maps_input
    tool.stage = stage
    tool.conversions = conversions
    if authored is not None:
        input_schema, tool.authored_arguments = authored
        tool.parameters = _with_property_objects(input_schema)
    return tool


def _with_property_objects(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` with each property's boolean schema as the object schema of the same meaning.

    A tool's parameters are read as objects, an omitted argument's default among them.
    """
    properties = schema.get("properties", {})
    if not any(isinstance(subschema, bool) for subschema in properties.values()):
        return schema
    objects: dict[bool, dict[str, Any]] = {True: {}, False: {"not": {}}}
    return {
        **schema,
        "properties": {
            name: dict(objects[subschema]) if isinstance(subschema, bool) else subschema
            for name, subschema in properties.items()
        },
    }


def merge_fixed(mapped: dict[str, Any], fixed: dict[str, Any], *, preset: str) -> dict[str, Any]:
    """Merge the preset's ``fixed`` kwargs over the ``mapped`` arguments; a fixed value is never overridden.

    Recurses where both sides hold a dict at a key; any other key on both sides raises
    :class:`~fastmcp.exceptions.ToolError` naming its dotted path. Neither input is mutated:
    ``fixed`` is a bind's shared constants reused across every call, so a fixed-only subtree is
    copied into the result (:func:`fixed_value_copy`).
    """
    return _merge_fixed(mapped, fixed, preset=preset, path="")


def _merge_fixed(mapped: dict[str, Any], fixed: dict[str, Any], *, preset: str, path: str) -> dict[str, Any]:
    merged = dict(mapped)
    for key, fixed_value in fixed.items():
        dotted = f"{path}{key}"
        if key not in mapped:
            merged[key] = fixed_value_copy(fixed_value)
            continue
        mapped_value = mapped[key]
        if isinstance(mapped_value, dict) and isinstance(fixed_value, dict):
            merged[key] = _merge_fixed(mapped_value, fixed_value, preset=preset, path=f"{dotted}.")
            continue
        raise ToolError(
            f"preset {preset!r} input map sets {dotted}, which the preset fixes; a fixed value cannot be overridden"
        )
    return merged


def _validate_caller_object(preset: str, caller_object: dict[str, Any], input_schema: dict[str, Any]) -> None:
    """Validate the caller's object against the authored ``input_schema`` of ``preset``.

    FastMCP validates no caller against an authored schema, so a mismatch is raised as the
    refusal of the preset's arguments, reaching the caller unmasked: the place and the rule it
    breaks, never the value.
    """
    try:
        validate_against_json_schema(caller_object, input_schema, redact_value=True)
    except JsonSchemaValidationError as exc:
        refusal = f"caller input does not match the preset's input_schema: {exc}"
        raise ToolArgumentsRefusedError(preset, refusal) from exc


def _mapped_arguments(
    fixed_kwargs: dict[str, Any], stored_fixed: dict[str, Any], name: str, input_schema: dict[str, Any], input_map: str
) -> AuthoredArguments:
    """What makes the base's arguments of the caller's object by the ``input_map`` of the preset ``name``.

    The object is validated against ``input_schema``, the map is run with ``$fixed`` bound to the
    stored fixed kwargs and ``$converted`` to the converted files, and the fixed kwargs are merged over
    the mapped arguments (:func:`merge_fixed`), which the base validates. The map decides where the
    caller's data goes, so the base needs no ``PresetInputSchemaSupport``. The map composes in the view
    of the jq library of the preset's owner, as the preset stands at the call: the ``owner`` given, else
    read here, where a preset that is gone refuses it.
    """

    async def map_arguments(
        caller_object: dict[str, Any], converted: Mapping[str, Any], owner: str | None
    ) -> dict[str, Any]:
        _validate_caller_object(name, caller_object, input_schema)
        try:
            async with bound_view(owner if owner is not None else await preset_owner(name)):
                variables = {"fixed": stored_fixed, "converted": dict(converted)}
                mapped = await run_jq_first(input_map, caller_object, variables=variables)
        except PresetGoneError as exc:
            raise ToolError(str(exc)) from None
        except (JqProgramError, TypeError) as exc:
            # The jq text can quote ``$fixed`` or the caller's values: it stays in the server log.
            logger.warning("preset %r input map failed: %s", name, exc)
            raise ToolError(f"preset {name!r} input map failed") from None
        if not isinstance(mapped, dict):
            raise ToolError(
                f"preset {name!r} input map must produce an object of the base tool's arguments, "
                f"got {type(mapped).__name__}"
            )
        return merge_fixed(mapped, fixed_kwargs, preset=name)

    return map_arguments


def deep_merge(baked: dict[str, Any], caller: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge ``caller`` over ``baked`` with CALLER-WINS-PER-KEY semantics.

    Recurses ONLY where both sides hold a dict.

    Applied per key:

    - key in both, both values dicts -> recurse (nested deep merge).
    - key in both, otherwise (scalars, lists, or mismatched types) -> the caller's
      value REPLACES the baked one (lists REPLACE, never concatenate; scalars are not
      coerced).
    - key only in ``baked`` -> the baked value fills the gap.
    - key only in ``caller`` -> the caller value passes through.

    Neither input is mutated; a fresh dict is returned. The result shares NO mutable state
    with ``baked``: a baked-only subtree (one no caller key overrides) is DEEP-COPIED into
    the result, not aliased — save an immutable :class:`~tai42_contract.secrets.SecretValue`
    leaf, which is aliased (it refuses deepcopy by design and cannot be mutated), its
    enclosing containers still copied. ``baked`` is a bind's shared payload defaults reused
    across every call, so aliasing a mutable subtree would let a consumer that mutates the
    forwarded merged payload poison those defaults for all later calls. Caller-supplied
    values, by contrast, come from a fresh per-call object and are taken by reference (a
    caller never shares state across calls).
    """
    # Baked-only keys are the sole aliasing seam (keys in ``caller`` are overwritten in the
    # loop below by either a recursion result or the caller's own value): deep-copy their
    # values so the returned object owns them and can never reach back into the shared defaults.
    merged: dict[str, Any] = {
        key: (value if key in caller else fixed_value_copy(value)) for key, value in baked.items()
    }
    for key, caller_value in caller.items():
        baked_value = baked.get(key)
        if key in baked and isinstance(baked_value, dict) and isinstance(caller_value, dict):
            merged[key] = deep_merge(baked_value, caller_value)
        else:
            merged[key] = caller_value
    return merged


def _payload_arguments(
    fixed_kwargs: dict[str, Any], name: str, input_schema: dict[str, Any], payload_arg: str
) -> AuthoredArguments:
    """What routes the caller's object, validated against ``input_schema``, into the base's ``payload_arg``.

    Mechanism only — no base-tool knowledge in the kernel. FastMCP validates no caller against an
    authored schema, so a missing-required, wrong-typed, or ``additionalProperties``-forbidden field
    is rejected LOUDLY here as a caller (client) error, never routed raw into the base tool. The
    object is the base's ``payload_arg`` alongside the baked ``fixed_kwargs``.

    ONE ``fixed_kwargs`` key is special: the ``payload_arg`` itself. Baking it lets the
    author supply partial DEFAULTS for the payload rather than an absolute constant that
    would discard the caller's whole validated object. Such a baked default MUST be a JSON
    object (dict) — a non-dict is a LOUD authoring error raised HERE at bind time (so the
    dry-run bake surfaces it as a 400 at save, not on the first call). At call time the
    caller's object deep-merges OVER the baked defaults, caller-wins-per-key
    (:func:`deep_merge`); the merged object — what the base tool actually sees — is what is
    validated and routed. Every OTHER ``fixed_kwargs`` key stays an absolute hidden
    constant.
    """
    baked_payload_present = payload_arg in fixed_kwargs
    baked_payload_defaults: dict[str, Any] = {}
    if baked_payload_present:
        raw_baked_payload = fixed_kwargs[payload_arg]
        if not isinstance(raw_baked_payload, dict):
            raise ValueError(
                f"preset {name!r} bakes a non-dict default for the payload argument "
                f"{payload_arg!r} while declaring an input_schema (got "
                f"{type(raw_baked_payload).__name__}); a baked payload default must be a "
                "JSON object so the caller's fields can deep-merge over it"
            )
        baked_payload_defaults = raw_baked_payload
    constants = {key: value for key, value in fixed_kwargs.items() if key != payload_arg}

    async def route_payload(
        caller_object: dict[str, Any], _converted: Mapping[str, Any], _owner: str | None
    ) -> dict[str, Any]:
        # Step 1: validate the caller's OWN object, so a caller mistake surfaces verbatim.
        _validate_caller_object(name, caller_object, input_schema)
        if not baked_payload_present:
            return {**fixed_value_copy(constants), payload_arg: caller_object}
        # The baked payload is a set of DEFAULTS: deep-merge the caller OVER it,
        # caller-wins-per-key. The merged object is what the base tool actually sees.
        merged = deep_merge(baked_payload_defaults, caller_object)
        # Step 2: validate the MERGED object. The caller already cleared step 1, so a
        # fresh violation here is induced by the preset's baked defaults — attribute it
        # to the preset by name (the caller's own object alone would have passed). A secret is judged
        # by its value, which no refusal shows, and goes on to the base wrapped.
        try:
            validate_against_json_schema(unwrap_secrets(merged), input_schema, redact_value=True)
        except JsonSchemaValidationError as exc:
            raise FastMCPValidationError(
                f"preset {name!r}'s baked payload defaults produce an input that does not match its input_schema: {exc}"
            ) from exc
        return {**fixed_value_copy(constants), payload_arg: merged}

    return route_payload
