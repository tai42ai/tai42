"""The preset map rules, shared by the bind kernel and the document check.

An input map needs an input schema (it maps what the caller sends, which the schema describes)
and may read the stored fixed kwargs as ``$fixed`` and what the caller's files were converted to as
``$converted``; an output map reads only the result. Both are the preset's owner's texts.
"""

from __future__ import annotations

from tai42_contract.template import TemplatedText
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import compile_check
from tai42_kit.utils.render import resolve_text_body

from tai42_skeleton.template.stored_uses import TextHolder

INPUT_MAP_VARIABLES: tuple[str, ...] = ("fixed", "converted")
OUTPUT_MAP_VARIABLES: tuple[str, ...] = ()


class PresetMapError(ValueError):
    """A preset's map is refused: an input map without an input schema, or a map the jq compile check refuses."""


async def resolve_preset_maps(
    name: str,
    body_input_map: TemplatedText | str | None,
    body_output_map: TemplatedText | str | None,
    *,
    has_input_schema: bool,
    owner: TextHolder,
) -> tuple[str | None, str | None]:
    """Resolve the preset ``name``'s two maps to their jq texts and prove each passes the jq compile check.

    A text that cannot be rendered or is empty raises
    :class:`~tai42_kit.utils.render.TextBodyError`; an input map without an input schema and a
    map the jq compile check refuses raise :class:`PresetMapError`. Each map is rendered with the right
    of the principal ``owner`` answers and compiled in that principal's view of the jq library.
    """
    input_map = await resolve_text_body(f"preset {name!r} input_map", body_input_map, holder=owner)
    output_map = await resolve_text_body(f"preset {name!r} output_map", body_output_map, holder=owner)
    if input_map is not None:
        if not has_input_schema:
            raise PresetMapError("an input map needs an input schema that describes what the caller sends")
        await _check_map("input_map", input_map, INPUT_MAP_VARIABLES, owner)
    if output_map is not None:
        await _check_map("output_map", output_map, OUTPUT_MAP_VARIABLES, owner)
    return input_map, output_map


async def _check_map(field: str, program: str, variables: tuple[str, ...], owner: TextHolder) -> None:
    try:
        async with bound_view(await owner()):
            await compile_check(program, variables=variables)
    except JqProgramError as exc:
        raise PresetMapError(f"{field} is refused: {exc}") from exc
