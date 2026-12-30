"""Whose view of the jq library a preset's programs compose in: the preset's owner, as its record stands when asked."""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import ValidationError
from tai42_contract.access_control import acting_principal
from tai42_contract.app import tai42_app
from tai42_contract.errors import ErrorKind
from tai42_contract.presets import PRESET_KIND, PresetNotFoundError
from tai42_contract.template import TemplatedText

from tai42_kit.ownership import held_name_gone

__all__ = ["PresetGoneError", "given_text_owner", "preset_owner"]


class PresetGoneError(LookupError):
    """No preset stands under a name in use; the message is a held name's words."""

    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND

    def __init__(self, preset: str) -> None:
        """Build the refusal for ``preset``."""
        super().__init__(held_name_gone(PRESET_KIND.noun.one, preset))


async def preset_owner(preset: str) -> str:
    """The owner of ``preset`` as its record stands; raises :class:`PresetGoneError` where none does."""
    try:
        return (await tai42_app.presets.store.preset_ownership(preset)).owner
    except PresetNotFoundError as exc:
        raise PresetGoneError(preset) from exc


async def given_text_owner(text: TemplatedText, *argument: str) -> str | None:
    """The principal whose text ``text`` is, which a tool's call took at the path ``argument`` of its arguments.

    It is the owner of the innermost preset in flight that fixes the text there; where none does, the
    text is the caller's, the acting principal's. Raises :class:`PresetGoneError` where a preset that may
    fix it is gone.
    """
    for frame in reversed(tai42_app.interactions.current_record_frames()):
        if frame.kind != PRESET_KIND.key:
            continue
        try:
            fixed = await tai42_app.presets.store.get_active_kwargs(frame.name)
        except PresetNotFoundError as exc:
            raise PresetGoneError(frame.name) from exc
        if _text_at(fixed, argument) == text:
            return await preset_owner(frame.name)
    return acting_principal()


def _text_at(fixed: Any, argument: tuple[str, ...]) -> TemplatedText | None:
    """The templated text the arguments ``fixed`` hold at the path ``argument``, ``None`` where they hold none."""
    for key in argument:
        if not isinstance(fixed, dict):
            return None
        fixed = fixed.get(key)
    try:
        return TemplatedText.model_validate(fixed)
    except ValidationError:
        return None
