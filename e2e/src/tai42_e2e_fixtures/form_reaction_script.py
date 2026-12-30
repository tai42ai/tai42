"""The scripted form reaction's name and the list its answers are left on, importable without registering the probe."""

from __future__ import annotations

from typing import Final

#: The reaction handler that answers each of its calls with the next answer a test left for the form.
SCRIPTED_FORM_REACTION: Final = "e2e_scripted_form_reaction"


def reaction_answers_key(interaction_id: str) -> str:
    """The probe-store list the form ``interaction_id`` takes its reactions' answers from, oldest first.

    Each is JSON: the form update to answer, or ``null`` for a call that raises.
    """
    return f"e2e:form-answers:{interaction_id}"


__all__ = ["SCRIPTED_FORM_REACTION", "reaction_answers_key"]
