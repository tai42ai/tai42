"""The process-wide preset-rename cascade registry — the body behind ``app.tools.register_rename_cascade``.

A holder of records keyed on a preset/tool name registers an async cascade that, given the old and
the new name of one tool a rename moves, re-keys what it holds against the old name onto the new.
The rename calls EVERY registered cascade once for each tool it moves (the preset, then each
extension branch tool bound off it), once the new name is bound and before the old name is torn
down; a cascade raising fails the rename loudly and the rename calls back every cascade it already
applied with the names swapped.

A preset whose name another tool or a module's preset took is moved with no holder or referee
asked, both to its displaced key (``<name>~<n>``, a name nothing is bound under) and from there to
the name its owner gives it: the cascades are called for the record's own name alone, and not at
all where another tool holds the name it leaves.
"""

from __future__ import annotations

from tai42_contract.tools import ToolRenameCascade

from tai42_skeleton.tools.provider_registry import ProviderRegistry


class ToolRenameCascadeRegistry(ProviderRegistry[ToolRenameCascade]):
    """The process-wide registry of preset-rename cascades."""

    noun = "rename cascade"
