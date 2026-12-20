"""Kit-level checks on the stored template ids a write names, shared by the platform and its stand-ins.

They are the guard for a caller-supplied store key (``tai42_kit.template.path_guard``), the check
that every referenced id is a stored template (``tai42_kit.template.references``), and how the
faults of store reads run together reach the caller (``tai42_kit.template.concurrent_faults``).
Importers name the submodule; this package re-exports nothing.
"""
