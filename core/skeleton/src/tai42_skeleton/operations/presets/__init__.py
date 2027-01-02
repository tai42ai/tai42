"""Preset operations — author and read versioned presets over the live engine.

A preset is a base tool + baked ``fixed_kwargs`` + extension combos, persisted as a
versioned document and registered as a live named tool. These operations are the
single source of truth for the preset surface: the HTTP routes in
``routers/presets.py`` are thin adapters over them, and the MCP projection binds
each as a tool (so extensions wrap it and other presets can bake over it).

Every mutating door validates a body CAN bind BEFORE any store write (a bad edit is
a loud 400, never a committed version that can never bind), persists THEN registers,
compensates a residual register failure by re-pointing the store so store + live
never diverge, and fans the rebind/removal out on the worker bus — embedding that
per-worker fleet report in the mutation response (the ``fanout`` field, the same shape
the template writers return) so a deployer has the read-your-writes barrier signal the
platform already computes, not merely a log line. The concrete app
singleton (``from tai42_skeleton.app import instance``) is reached for the store view,
the register/reload engine, the generic versioned store (the HARD delete the view
does not expose), and ``emit_list_changed``. Success values are returned bare — the
route adapter wraps them in ``{"data": ...}`` at the HTTP edge.
"""
