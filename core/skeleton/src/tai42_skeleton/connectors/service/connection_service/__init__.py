"""Connection lifecycle — connect, reconnect, their completion, sub-services, settings, sharing, disconnect, ending.

Single-namespace: a connection is keyed by its uuid4 ``connection_id`` alone
(globally unique). Every record read-modify-write runs under
``connection_lock`` so concurrent writers serialise on a lock-on-write basis.
The lock is best-effort (a Redis outage lets the body run unlocked), so each
read-modify-write additionally persists via compare-and-set on the ciphertext
it loaded: a writer that lost the race raises
:class:`ConcurrentConnectionUpdateError` instead of clobbering the peer's record
(e.g. a concurrently-rotated refresh token).

The lifecycle operations reach their external collaborators through this package
namespace (``get_connector``, ``token_store``, ``load_record``,
``load_record_with_blob``, ``load_connection``, ``connection_lock``, ``clear_refresh_cooldown``,
``broadcast``, and the ``state`` module): the operation modules read them as
attributes here at call time, so overriding one on this package object reaches
every operation. They are bound before the operation modules are
imported so the attributes exist as those modules bind against this package.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tai42_skeleton.connectors.oauth import state as state
from tai42_skeleton.connectors.providers.registry import get_connector as get_connector
from tai42_skeleton.connectors.runtime.locks import clear_refresh_cooldown as clear_refresh_cooldown
from tai42_skeleton.connectors.runtime.locks import connection_lock as connection_lock
from tai42_skeleton.connectors.store import token_store as token_store
from tai42_skeleton.connectors.store.persistence import ConnectionNotFoundError as ConnectionNotFoundError
from tai42_skeleton.connectors.store.persistence import load_connection as load_connection
from tai42_skeleton.connectors.store.persistence import load_record as load_record
from tai42_skeleton.connectors.store.persistence import load_record_with_blob as load_record_with_blob
from tai42_skeleton.operations._broadcast import broadcast as broadcast

from .complete import complete_connect
from .disconnect import disconnect
from .listing import list_tools_again
from .patch import patch_sub_services
from .persist import ConcurrentConnectionUpdateError
from .settings import write_settings
from .share import write_sharing
from .start import start_connect, start_reconnect
from .write_error import write_error

# Re-exported so callers import the lifecycle errors + operations from one place.
__all__ = [
    "ConcurrentConnectionUpdateError",
    "ConnectionNotFoundError",
    "complete_connect",
    "disconnect",
    "list_tools_again",
    "patch_sub_services",
    "start_connect",
    "start_reconnect",
    "write_error",
    "write_settings",
    "write_sharing",
]


# -- Protocol conformance -------------------------------------------------

if TYPE_CHECKING:
    # This package IS the ConnectionService implementation (free functions, no
    # implementing class). Bind those functions as staticmethods so pyright checks
    # them structurally against the contract Protocol: a signature drift fails the
    # ``_CONFORMS`` assignment below at type-check time.
    from tai42_contract.connectors.service import ConnectionService as _ConnectionServiceProtocol

    class _ModuleConnectionService:
        start_connect = staticmethod(start_connect)
        start_reconnect = staticmethod(start_reconnect)
        complete_connect = staticmethod(complete_connect)
        disconnect = staticmethod(disconnect)
        patch_sub_services = staticmethod(patch_sub_services)

    _CONFORMS: _ConnectionServiceProtocol = _ModuleConnectionService()
