"""The platform subject-keyed state store — the record substrate the states facet reads and writes through.

A door-agnostic contract facet (``tai42_app.states``) reads and writes a subject's document
through this store.

This package owns the Postgres seam (:mod:`.store`), the validate + apply service
(:mod:`.service`) with the write-provenance chokepoint, the component identity and boot
gate (:mod:`.db`), the shipped-template seed applier (:mod:`.seeds`), and the backup
section (:mod:`.backup`). The doors, routers and builtin tools live in
their neighbouring feature packages, reaching the store through the service and facet.
"""
