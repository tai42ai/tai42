"""The process-wide state-template detach referee registry — the body behind ``app.tools.register_detach_referee``.

A holder of door bindings that name templates (a plugin's state bindings, or the
platform's own preset/route/hook/schedule bindings) registers an async referee that, given
the ``(state name, template name)`` about to be detached, answers one ``ReferenceHolder`` per
live binding that still names that template on that state (empty = no objection), and changes
nothing (the detach preview calls it too). The detach gate consults EVERY registered referee
and blocks the detach when any answer is non-empty; a referee raising fails the detach loudly
(never a silent bypass).
"""

from __future__ import annotations

from tai42_contract.tools import StateTemplateDetachReferee

from tai42_skeleton.tools.provider_registry import ProviderRegistry


class StateTemplateDetachRefereeRegistry(ProviderRegistry[StateTemplateDetachReferee]):
    """Process-wide registry of state-template detach referees."""

    noun = "detach referee"
