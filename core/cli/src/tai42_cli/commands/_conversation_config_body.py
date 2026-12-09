"""Assemble the conversation-config ``PUT`` body: the fields the caller gave, laid over the stored config.

The ``PUT`` replaces the whole row, so a field the caller did not give is carried over from
the stored config; a field the caller cleared is sent as ``null``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tai42_cli.commands._common import refuse_value_with_its_clear
from tai42_cli.commands._state_binding_options import load_state_binding

# The config's key rides the URL path, never the body.
_KEY_FIELDS = frozenset({"target_kind", "target_name"})


@dataclass(frozen=True)
class ConfigFieldOptions:
    """The raw ``config-set`` option values; ``None`` (or ``False`` for a clear) means not given."""

    multichannel: bool | None = None
    greeting_template: str | None = None
    clear_greeting_template: bool = False
    state_binding: str | None = None
    state_binding_file: str | None = None
    clear_state_binding: bool = False

    def changed_fields(self) -> dict[str, Any]:
        """The fields to set, each with its new value (``None`` for a cleared one); an omitted field is absent."""
        refuse_value_with_its_clear(
            "--greeting-template", given=self.greeting_template is not None, cleared=self.clear_greeting_template
        )
        refuse_value_with_its_clear(
            "--state-binding",
            given=self.state_binding is not None or self.state_binding_file is not None,
            cleared=self.clear_state_binding,
        )
        changed: dict[str, Any] = {}
        if self.multichannel is not None:
            changed["multichannel"] = self.multichannel
        if self.greeting_template is not None or self.clear_greeting_template:
            changed["greeting_template"] = self.greeting_template
        state_binding = load_state_binding(self.state_binding, self.state_binding_file)
        if state_binding is not None or self.clear_state_binding:
            changed["state_binding"] = state_binding
        return changed


def config_put_body(stored: Mapping[str, Any] | None, changed: Mapping[str, Any]) -> dict[str, Any]:
    """The full ``PUT`` body: ``stored`` (``None`` for a new config) with ``changed`` laid over it."""
    kept = {field: value for field, value in (stored or {}).items() if field not in _KEY_FIELDS}
    return {**kept, **changed}
