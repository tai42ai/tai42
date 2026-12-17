"""Out-of-tree log of the module bodies ``side_effect_pkg`` runs.

Lives OUTSIDE any reloaded package, so its list survives the pop+reimport that
``import_or_reload_package`` performs on the package under test.
"""

from __future__ import annotations

MODULE_RUNS: list[str] = []
