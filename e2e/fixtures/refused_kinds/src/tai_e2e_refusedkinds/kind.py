"""The fixture's kind class: a scripted engine whose items are this plugin's, since a kind's item is read from the
spec packaged beside its class."""

from __future__ import annotations

from tai42_e2e_kinds.engine import ScriptedKind


class RefusedKind(ScriptedKind):
    """A scripted kind declared by this plugin."""
