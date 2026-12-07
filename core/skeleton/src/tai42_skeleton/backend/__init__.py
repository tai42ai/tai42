"""Backend feature: the execution-backend registration seam and the dispatch settings.

The :class:`~tai42_contract.backend.Backend` ABC is the contract; concrete worker
backends (celery/rq/arq) are external plugins that implement it and register via
``@tai42_app.backends.register_backend``. This package re-exports the ABC as the
registration seam, and the ``BACKEND_*`` settings group, so every process that loads
the feature registers the group (a serve worker reports and audits it, though only a
backend process reads it).
"""

from tai42_contract.backend import Backend

from tai42_skeleton.backend.settings import BackendSettings, base_backend_settings

__all__ = [
    "Backend",
    "BackendSettings",
    "base_backend_settings",
]
