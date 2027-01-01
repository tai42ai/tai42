"""Pooled clients + the generic client facade.

Each client subclasses ``PooledClient`` (per-loop pooling, satisfies the contract
``BaseClient`` Protocol) and is reached by class through ``client_ctx``. The
driver each impl needs is declared by an extra (``tai42-kit[curl]`` /
``[postgres]``); import a driver submodule only when its driver is installed.

:func:`request_once` rides on the ``curl`` extra's driver, so it is loaded on its first access.
"""

from typing import TYPE_CHECKING

from tai42_contract.errors import ClientDisconnectedError

from tai42_kit.clients.base import (
    PooledClient,
    advance_client_epoch,
    current_client_epoch,
    drain_epoch,
)
from tai42_kit.clients.facade import client_ctx
from tai42_kit.clients.scope import connection_scope
from tai42_kit.clients.settings import (
    ClientSettings,
    PostgresConnectionOptions,
    PostgresConnectionSettings,
    RedisConnectionOptions,
    RedisConnectionSettings,
    RedisConnectionSettingsBase,
)

if TYPE_CHECKING:
    from tai42_kit.clients.impl.curl_request import request_once

__all__ = [
    "ClientDisconnectedError",
    "ClientSettings",
    "PooledClient",
    "PostgresConnectionOptions",
    "PostgresConnectionSettings",
    "RedisConnectionOptions",
    "RedisConnectionSettings",
    "RedisConnectionSettingsBase",
    "advance_client_epoch",
    "client_ctx",
    "connection_scope",
    "current_client_epoch",
    "drain_epoch",
    "request_once",
]


def __getattr__(name: str) -> object:
    """Load :func:`request_once`, which needs the ``curl`` extra, on its first access."""
    if name == "request_once":
        from tai42_kit.clients.impl.curl_request import request_once

        return request_once
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
