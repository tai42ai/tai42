"""The arq :class:`~tai42_kit.backend.ManagedBackend` implementation.

Declarations only: the one launch subcommand this backend accepts and the
runtime it selects. Everything host-shaped around that runtime — subcommand
dispatch, the boot-readiness gate, composed warm/cold shutdown wiring and
drain-on-cancellation — comes from the shared base.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from tai42_contract.app import tai42_app
from tai42_contract.backend.runtime import CONSUMING_RUNTIME, BackendRuntime
from tai42_kit.backend import ManagedBackend

from tai42_backend_arq.settings import ArqSettings, arq_settings
from tai42_backend_arq.worker import ArqWorkerRuntime


class ArqBackend(ManagedBackend):
    """arq execution backend: the worker runtime that executes enqueued work."""

    label = "arq"
    runtimes: ClassVar[Mapping[str, type[BackendRuntime]]] = {CONSUMING_RUNTIME: ArqWorkerRuntime}

    @property
    def dispatch_settings(self) -> ArqSettings:
        """The ``ARQ_`` env group, read live."""
        return arq_settings()


# Plain call (not decorator) so ``ArqBackend`` keeps its concrete class type.
tai42_app.backends.register_backend(ArqBackend)
