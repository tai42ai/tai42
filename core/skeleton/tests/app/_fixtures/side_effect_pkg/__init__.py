"""Fixture package each of whose modules records its body's run.

Used to prove a module body runs exactly once per import: the discovery step must not
import the package to recurse (that would run this ``__init__`` a second time — the
"already registered" double-register bug), and an import pass runs each body once
whichever of its rows comes first.
"""

from .. import counter_probe

counter_probe.MODULE_RUNS.append("side_effect_pkg")
