"""The save check of one jq expression: it renders, and its program compiles in its record owner's view."""

from __future__ import annotations

from collections.abc import Iterable

from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import compile_check
from tai42_kit.utils.render import render_templated_text


class ExpressionRefusedError(ValueError):
    """An expression that does not render or whose program the jq compile check refuses; the message names its field."""


async def assert_expression_compiles(
    field: str,
    text: TemplatedText,
    *,
    owner: str | None,
    variables: Iterable[str] = (),
    takes_empty: bool = False,
) -> None:
    """Render ``text`` as the caller and compile it in ``owner``'s view of the jq library, declaring ``variables``.

    A text that cannot be rendered as authored and a program the compile check refuses raise
    :class:`ExpressionRefusedError` naming ``field``; any other failure propagates. ``takes_empty`` accepts a text
    that renders empty, for a record whose run evaluates none then; without it the compile check refuses that text.
    """
    try:
        program = await render_templated_text(text)
    except TemplateRenderError as exc:
        raise ExpressionRefusedError(f"{field} {exc}") from exc
    if takes_empty and not program:
        return
    try:
        async with bound_view(owner):
            await compile_check(program, variables=variables)
    except JqProgramError as exc:
        raise ExpressionRefusedError(f"{field} is refused: {exc}") from exc


__all__ = ["ExpressionRefusedError", "assert_expression_compiles"]
