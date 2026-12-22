"""The platform-side runs index — one enumerable row per run.

Persisted in the skeleton's own Postgres so a deployment can list its runs WITHOUT the
observability vendor.

A "run" is one OUTERMOST tool dispatch, whatever door it entered through, or one session turn:
the dispatch scope writes one row per outermost dispatch through the chokepoint
(:mod:`tai42_skeleton.runs.chokepoint`); a nested dispatch is part of its outermost run and is
no row of its own. This package is enumeration only: the store (:mod:`tai42_skeleton.runs.store`),
the read/export/prune operations (:mod:`tai42_skeleton.operations.runs`), and the HTTP surface
(:mod:`tai42_skeleton.routers.runs`).
"""
