"""A submodule so discovery has a subpackage/leaf to enumerate; it imports its sibling."""

from .. import counter_probe
from . import sibling  # noqa: F401 - the name the import binds here is what a test reads

counter_probe.MODULE_RUNS.append("side_effect_pkg.child")
