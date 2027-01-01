"""Connectors feature — the connections the installed items' connectors make, and their resolution.

Domain/wire models + ABCs live in ``tai42_contract.connectors``; this package owns the runtime
implementation (oauth/, store/, runtime/, service/, stdio/), reached on demand by the app and the
mcp adapter. A connection is handed out by the resolver (:mod:`.runtime.resolver`) at the moment
of use; the mcp-resident token-injection glue (:mod:`tai42_skeleton.connectors.token_injection`),
the structured error a connector's call answers with (:mod:`tai42_skeleton.connectors.structured_errors`)
and the connector-secret log rule (:mod:`tai42_skeleton.connectors.meta_log_redactor`) sit
alongside the engine.
"""

from tai42_contract.connectors.errors import ConnectionRefusedByResolverError, ConnectorError
from tai42_contract.connectors.models import ConnectionRecord, ConnectorRef
from tai42_contract.connectors.store import ConnectorTokenStore

from tai42_skeleton.connectors.runtime.refresh import (
    ConnectorAuthExpiredError,
    ConnectorConnectionError,
    ConnectorInsufficientScopeError,
    ConnectorReconnectRequiredError,
    ConnectorRefreshFailingError,
    force_refresh,
    serve_record,
)
from tai42_skeleton.connectors.runtime.resolver import (
    resolve_connection,
    resolve_named_connection,
    resolve_shared_connection,
)

__all__ = [
    "ConnectionRecord",
    "ConnectionRefusedByResolverError",
    "ConnectorAuthExpiredError",
    "ConnectorConnectionError",
    "ConnectorError",
    "ConnectorInsufficientScopeError",
    "ConnectorReconnectRequiredError",
    "ConnectorRef",
    "ConnectorRefreshFailingError",
    "ConnectorTokenStore",
    "force_refresh",
    "resolve_connection",
    "resolve_named_connection",
    "resolve_shared_connection",
    "serve_record",
]
