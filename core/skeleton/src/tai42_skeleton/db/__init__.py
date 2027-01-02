"""Skeleton-side wiring for the kit migration framework.

The kit owns the runner (:mod:`tai42_kit.db`) and the central database registry;
this package owns the skeleton's integration: chain discovery for the skeleton and
installed plugins (:mod:`.discovery`), the boot-time schema gate every epoch build runs
over the platform chains and the chain of every plugin the manifest loads
(:mod:`.boot_gate`), and the fleet-wide advisory lock a
read-then-write takes to stay atomic across processes (:mod:`.locks`).
"""
