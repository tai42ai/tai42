"""A submodule so discovery has a subpackage/leaf to enumerate; it imports its sibling."""

from .. import counter_probe
from . import sibling

counter_probe.MODULE_RUNS.append("side_effect_pkg.child")

CHILD = sibling.SIBLING
