"""The preset body model — the typed JSON ``body`` a preset stores under ``kind="preset"``.

The store is the generic versioned-document store. This is the SHAPE only. The concrete view that validates
and reshapes it (and applies the carry-forward sentinel documented on
:meth:`~tai42_contract.presets.PresetStore.save_version`) lives in the skeleton,
mirroring the AC-policy view — a contract holds models, never logic.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field

from tai42_contract.manifest import ExtensionCombo
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import EXPRESSION_ANNOTATION_KEY, TemplatedText, expression_annotation

PRESET_INPUT_MAP_ANNOTATION: dict[str, Any] = expression_annotation(
    label="input map",
    blurb="the caller's object, validated against the preset's input_schema",
    variables=[
        ("fixed", "the preset's stored fixed_kwargs", {"limit": 10}),
        (
            "converted",
            "what the preset's conversions made of the caller's files, keyed by each file's media id or served"
            " reference as the caller wrote it; a file whose format no conversion names has no key",
            {
                "<media id>": {
                    "format": "text/plain",
                    "tool": "document_link_to_text",
                    "url": "<the result's served reference>",
                    "text": "<the whole text>",
                    "error": None,
                }
            },
        ),
    ],
    returns="an object of the base tool's arguments, merged with fixed_kwargs",
    caveats=[
        "a key both the map result and fixed_kwargs set is refused, unless both values are objects,"
        " which merge key by key"
    ],
    sample={"query": "status"},
)
"""The expression annotation of a preset ``input_map``: its input document, its variables and result rule."""

PRESET_OUTPUT_MAP_ANNOTATION: dict[str, Any] = expression_annotation(
    label="output map",
    blurb="the base tool's result",
    returns="the mapped result, then validated against the preset's output_schema when one is set",
    caveats=["the map never runs over a result that carries a secret"],
    sample={"items": [{"id": "a"}]},
)
"""The expression annotation of a preset ``output_map``: its input document and result rule."""

PresetInputMap = Annotated[
    TemplatedText | str | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: PRESET_INPUT_MAP_ANNOTATION})
]
"""A preset ``input_map`` field type: a jq program (a ``str``, or a ``TemplatedText`` rendered to one), annotated.

Every surface that stores, edits, validates or reads back a preset's input map declares its field
(or flat parameter) with this type, so each generated schema carries the same expression annotation."""

PresetOutputMap = Annotated[
    TemplatedText | str | None, Field(json_schema_extra={EXPRESSION_ANNOTATION_KEY: PRESET_OUTPUT_MAP_ANNOTATION})
]
"""A preset ``output_map`` field type: a jq program (a ``str``, or a ``TemplatedText`` rendered to one), annotated.

Every surface that stores, edits, validates or reads back a preset's output map declares its field
(or flat parameter) with this type, so each generated schema carries the same expression annotation."""


class PresetBody(BaseModel):
    """The persisted body of a versioned preset.

    ``base_tool`` is the tool the preset binds; ``description`` is the preset's
    human description; ``fixed_kwargs`` are the baked kwargs (each becomes a
    hidden, fixed constant on the bound tool). ``extensions`` is a list of
    extension COMBOS — the SAME shape as a manifest ``extensions`` map value,
    each combo element an extension name or a ``{"name", "config"}`` mapping
    binding author config (e.g. an ``ask_external`` verifier) — fed unconverted
    to the structured runtime-attach API at register (an empty outer list means
    no extensions; an empty INNER combo is rejected by the model).
    ``output_schema`` is an optional author-set OUTPUT JSON Schema (an object
    schema): it is advertised as the bound tool's output schema and every result is validated
    against it at run time — a park is a suspend signal, not a result, and passes.
    ``input_schema`` is an optional author-set INPUT JSON
    Schema: it becomes the exposed named tool's input contract, and the caller's
    validated object is routed into the base tool's declared payload argument (see
    :class:`PresetInputSchemaSupport`). Only a base tool that DECLARES input-schema
    support accepts one; otherwise a set ``input_schema`` is a loud authoring error.

    ``input_map`` and ``output_map`` are optional jq programs. With an ``input_map`` the
    caller's object (validated against ``input_schema``, which the map requires) is mapped
    to the base tool's arguments, with the stored ``fixed_kwargs`` readable as ``$fixed`` and
    the outcomes of the preset's ``conversions`` as ``$converted``;
    the mapped object is merged with ``fixed_kwargs`` and a key both set is refused, so a
    fixed value is never overridden. The base tool's result then passes the output stage:
    ``output_map`` maps it, and ``output_schema`` validates what the map produced (or the
    raw result when there is no map). An output map never runs over a result that carries
    a secret. A ``str`` map is the jq program itself; a
    :class:`~tai42_contract.template.TemplatedText` is rendered to the program.

    ``conversions`` are the pairs of formats the caller's files are converted by; an empty
    list converts nothing.

    Each schema is the ``TemplatedText | dict`` union: an inline ``dict`` is the JSON
    Schema document itself; a :class:`~tai42_contract.template.TemplatedText` names a stored
    schema by ``id`` (or carries it inline as ``content``), rendered and parsed as JSON to the
    same schema at the point of use and save.

    Every field must survive carry-forward on a version save: dropping
    ``extensions`` would make the branch tools vanish on reload, dropping
    ``base_tool`` would break the bind, dropping ``description`` would strip the
    tool's description, dropping ``output_schema`` would silently un-enforce the
    structured output, dropping ``input_schema`` would silently un-enforce the
    structured input, dropping ``input_map`` or ``output_map`` would silently
    change what the base tool receives or what the caller gets back, and dropping
    ``conversions`` would leave the caller's files unconverted.

    A ``fixed_kwargs`` scalar-string value written ``!ENV ${VAR}`` is a SECRET
    REFERENCE, not a credential: the server resolves it from the environment at bind
    and the store keeps only the reference — never the resolved value.
    """

    base_tool: str
    description: str
    fixed_kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Baked kwargs, each a hidden fixed constant on the bound tool. A scalar-string "
            "value written `!ENV ${VAR}` (or `!ENV ${VAR:default}`) is a SECRET REFERENCE: "
            "the server resolves it from that environment variable server-side at bind and "
            "bakes the resolved value, while the stored body, its versions and any export "
            "keep only the reference — never the credential. A `:default` is baked and "
            "stored in the clear, so a credential must never be written as a default."
        ),
    )
    extensions: list[ExtensionCombo] = Field(default_factory=list[ExtensionCombo])
    output_schema: TemplatedText | dict[str, Any] | None = None
    input_schema: TemplatedText | dict[str, Any] | None = None
    input_map: PresetInputMap = None
    output_map: PresetOutputMap = None
    #: The OPTIONAL door-layer state binding this preset carries; the dispatch chokepoint
    #: resolves it from the active version stamp and merges it with any door binding. Like
    #: every other body field it must survive version carry-forward (dropping it would
    #: silently un-bind the preset's state injections/updates).
    state_binding: StateBinding | None = None
    conversions: list[ConversionLine] = Field(default_factory=list[ConversionLine])


class PresetInputSchemaSupport(BaseModel):
    """A base tool's declaration that it ACCEPTS a per-preset input schema.

    Most base tools declare none — their typed schema is fixed. A base tool that
    declares support names, via ``payload_arg``, the base tool's OWN argument the
    validated structured input is delivered under: a preset's ``input_schema``
    becomes the exposed named tool's input contract and the caller's validated
    object is routed into ``payload_arg`` on the base call.
    """

    payload_arg: str


class PresetSeedToolMeta(BaseModel):
    """The optional display metadata a :class:`PresetSeed` seeds onto its preset's tool_meta.

    Each field is applied only where the preset's tool_meta leaves it absent — a seed never overwrites
    an operator-set display value.

    ``display_name`` is the human tool title; ``tags`` label it in listings;
    ``folder_path`` is a ``/``-style path the applier resolves into the tool_meta
    folder tree (creating missing segments), never a raw stored string.
    """

    display_name: str | None = None
    tags: list[str] | None = None
    folder_path: str | None = None


class PresetSeed(BaseModel):
    """A declared default preset a plugin ships for import-time seeding.

    A seed names the preset (``name``), its human ``description``, the
    ``base_tool`` it binds, and the ``fixed_kwargs`` baked in — the same body a
    :class:`PresetBody` carries — plus the optional author ``input_schema`` /
    ``output_schema``, ``input_map`` / ``output_map``, the ``conversions`` of the caller's files and
    optional ``tool_meta`` display seed. The applier creates the preset from this
    shape where it is absent; the contract holds only the SHAPE, never the applier logic.

    A ``fixed_kwargs`` scalar-string value written ``!ENV ${VAR}`` is a SECRET
    REFERENCE, not a credential: the server resolves it from the environment at bind
    and the store keeps only the reference — never the resolved value.
    """

    name: str
    description: str
    base_tool: str
    fixed_kwargs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Baked kwargs, each a hidden fixed constant on the bound tool. A scalar-string "
            "value written `!ENV ${VAR}` (or `!ENV ${VAR:default}`) is a SECRET REFERENCE: "
            "the server resolves it from that environment variable server-side at bind and "
            "bakes the resolved value, while the stored body, its versions and any export "
            "keep only the reference — never the credential. A `:default` is baked and "
            "stored in the clear, so a credential must never be written as a default."
        ),
    )
    input_schema: TemplatedText | dict[str, Any] | None = None
    input_map: PresetInputMap = None
    output_map: PresetOutputMap = None
    output_schema: TemplatedText | dict[str, Any] | None = None
    tool_meta: PresetSeedToolMeta | None = None
    #: The OPTIONAL door-layer state binding the seed installs onto the preset it creates.
    state_binding: StateBinding | None = None
    conversions: list[ConversionLine] = Field(default_factory=list[ConversionLine])


class CarryForward:
    """Sentinel for a :meth:`~tai42_contract.presets.PresetStore.save_version` field the caller did not provide.

    Carry the ACTIVE value forward. ``fixed_kwargs`` / ``extensions`` / ``conversions`` clear with an
    empty container, so ``None`` is their carry-forward sentinel; ``output_schema`` / ``input_schema`` /
    ``input_map`` / ``output_map`` have no empty container (their cleared state IS ``None``), so each needs a
    distinct sentinel to tell "not provided" (carry forward) apart from an explicit
    ``None`` (clear).
    """

    __slots__ = ()

    def __repr__(self) -> str:
        """Render the stable sentinel name for logs and diffs."""
        return "CARRY_FORWARD"


CARRY_FORWARD = CarryForward()
