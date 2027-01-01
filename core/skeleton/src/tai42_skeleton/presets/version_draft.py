"""The fields sent for a new version of a preset, and what each one left out carries over from the active version."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tai42_contract.manifest import ExtensionElement
from tai42_contract.media_formats import ConversionLine
from tai42_contract.presets import CARRY_FORWARD, CarryForward, PresetBody
from tai42_contract.states.binding import StateBinding
from tai42_contract.template import TemplatedText


@dataclass(frozen=True)
class VersionDraft:
    """The fields sent for a new version; a field left out carries the active version's value forward.

    ``None`` is left out for ``fixed_kwargs``, ``extensions``, ``conversions`` and ``description``. The other fields are
    cleared by ``None``, so :data:`~tai42_contract.presets.CARRY_FORWARD` is their left out.
    """

    fixed_kwargs: dict[str, Any] | None = None
    extensions: list[list[ExtensionElement]] | None = None
    description: str | None = None
    output_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD
    input_schema: TemplatedText | dict[str, Any] | CarryForward | None = CARRY_FORWARD
    input_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD
    output_map: TemplatedText | str | CarryForward | None = CARRY_FORWARD
    state_binding: StateBinding | CarryForward | None = CARRY_FORWARD
    conversions: list[ConversionLine] | None = None

    def fields_over(self, active: PresetBody) -> dict[str, Any]:
        """The fields of the full body the new version stores over ``active``, not yet read by the body model."""

        def value(field: str) -> Any:
            sent = getattr(self, field)
            return getattr(active, field) if isinstance(sent, CarryForward) else sent

        return {
            "base_tool": active.base_tool,
            "description": active.description if self.description is None else self.description,
            "fixed_kwargs": active.fixed_kwargs if self.fixed_kwargs is None else self.fixed_kwargs,
            "extensions": active.extensions if self.extensions is None else self.extensions,
            "output_schema": value("output_schema"),
            "input_schema": value("input_schema"),
            "input_map": value("input_map"),
            "output_map": value("output_map"),
            "state_binding": value("state_binding"),
            "conversions": active.conversions if self.conversions is None else self.conversions,
        }

    def admitted(self, body: PresetBody) -> PresetBody:
        """``body`` as the save region takes it: with its state binding only where this draft sent one.

        A binding carried forward was admitted by the save that sent it.
        """
        return body.model_copy(update={"state_binding": None}) if self.carries_binding else body

    @property
    def carries_binding(self) -> bool:
        """Whether the state binding was left out."""
        return isinstance(self.state_binding, CarryForward)
