"""The process-wide tool-rename referee registry behind ``app.tools.register_rename_referee``.

A holder of tool-name references (a plugin, or a platform-internal wiring surface)
registers an async referee that, given the set of tool names a rename moves, answers, keyed
by name, one ``ReferenceHolder`` per live reference each name still has, and changes nothing
(the rename preview calls it too). The rename gate asks EVERY registered referee once, for the
old name and each extension branch tool bound off it together, and blocks the rename when any
answer holds; a referee raising fails the rename loudly (never a silent bypass).
"""

from __future__ import annotations

from tai42_contract.tools import ToolRenameReferee

from tai42_skeleton.tools.provider_registry import ProviderRegistry


class ToolRenameRefereeRegistry(ProviderRegistry[ToolRenameReferee]):
    """The process-wide list of registered tool-rename referees."""

    noun = "rename referee"
