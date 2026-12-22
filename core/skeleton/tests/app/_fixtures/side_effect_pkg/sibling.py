"""A submodule the package's ``child`` imports."""

from .. import counter_probe

counter_probe.MODULE_RUNS.append("side_effect_pkg.sibling")

SIBLING = True
