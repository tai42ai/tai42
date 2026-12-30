"""Connection lifecycle contract: start_connect, start_reconnect, complete_connect, disconnect, patch_sub_services.

The runtime implements :class:`ConnectionService`; callers depend only on this
Protocol and the data-holder result types it returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from tai42_contract.connectors.models import ConnectAskOutcome, ConnectionRecord, VendorRevocation
from tai42_contract.errors import ErrorKind

# -- Errors ---------------------------------------------------------------


class ConnectionConflictError(ValueError):
    """An act the connection's state, or another connection standing, does not allow (409)."""

    # A state-dependent collision — CONFLICT, overriding the BAD_INPUT its ValueError parentage gives.
    __tai_error_kind__ = ErrorKind.CONFLICT


# -- Flow operation -------------------------------------------------------


class FlowOperation(StrEnum):
    """The connection flow operation a result reports."""

    CONNECT = "connect"
    RECONNECT = "reconnect"
    TOGGLE_SUBSERVICE_ON = "toggle_subservice_on"


# -- Result types ---------------------------------------------------------


@dataclass(frozen=True)
class StartConnectResult:
    """Result of starting an ``oauth`` or ``external`` way: the flow id and the URL the person opens."""

    flow_id: str
    authorize_url: str


@dataclass(frozen=True)
class CompleteConnectResult:
    """Result of completing a started flow: the connection, where the flow ends, the operation.

    ``ask_outcome`` is what the flow says of the connect ask it named: ``ask`` alone where the ask was answered,
    empty where the flow named none.
    """

    connection_id: str
    return_url: str
    operation: FlowOperation
    ask_outcome: ConnectAskOutcome = field(default_factory=ConnectAskOutcome)


@dataclass(frozen=True)
class DisconnectResult:
    """Result of a disconnect: the vendor's answer, and the HTTP status it answered with where it did."""

    connection_id: str
    vendor_revocation: VendorRevocation
    vendor_status: int | None


@dataclass(frozen=True)
class PatchResult:
    """Result of a sub-service patch: enabled services and any consent flow."""

    connection_id: str
    enabled_sub_services: list[str]
    consent_required: bool
    flow_id: str | None
    authorize_url: str | None


# -- Service protocol -----------------------------------------------------


@runtime_checkable
class ConnectionService(Protocol):
    """Connection lifecycle operations over the encrypted connection store, for the acting principal."""

    async def start_connect(
        self,
        *,
        owner: str,
        connector_id: str,
        way: str,
        fields: dict[str, str],
        return_url: str | None,
        origin: str,
        ask: str | None = None,
    ) -> StartConnectResult | ConnectionRecord:
        """Begin a connect of one of the connector's ways.

        An ``oauth`` or ``external`` way persists its flow state, ``ask`` among it for its completion
        to answer, and returns the URL the person opens; a ``form`` or ``none`` way stores the
        connection and returns the record.
        """
        ...

    async def start_reconnect(
        self,
        *,
        connection_id: str,
        way: str | None,
        fields: dict[str, str],
        return_url: str | None,
        origin: str,
        ask: str | None = None,
    ) -> StartConnectResult | ConnectionRecord:
        """Re-run the connection's own way, or re-make it under another of the connector's ways.

        An ``oauth`` or ``external`` way carries ``ask`` to its completion, as :meth:`start_connect` does.
        """
        ...

    async def complete_connect(
        self,
        *,
        flow_id: str,
        code: str | None,
        iss: str | None = None,
        error: str | None = None,
        extras: dict[str, str] | None = None,
    ) -> CompleteConnectResult:
        """Finish a flow from its redirect: exchange the code, persist the record, complete the flow's ask.

        ``iss`` and ``error`` are the redirect's parameters: the issuer is checked against the one
        the sign-in was started with before ``error`` or ``code`` is acted on. ``extras`` are what
        an ``external`` way's page ended the flow with beside the code.
        """
        ...

    async def disconnect(self, *, connection_id: str) -> DisconnectResult:
        """Disconnect a connection: best-effort vendor revoke, then purge the record."""
        ...

    async def patch_sub_services(
        self,
        *,
        connection_id: str,
        desired: list[str],
        return_url: str | None,
        origin: str,
    ) -> PatchResult:
        """Toggle which sub-services are enabled; one whose scopes are not granted forks to a consent flow."""
        ...
