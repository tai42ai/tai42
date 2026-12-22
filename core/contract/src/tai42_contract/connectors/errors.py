"""Errors raised by the connectors contract."""

from __future__ import annotations

from tai42_contract.errors import ErrorKind


class ConnectorError(Exception):
    """Base exception for connector store / control-plane failures."""

    # Base store/control-plane fault — the backend the caller delegates to, like the other error-family bases.
    __tai_error_kind__ = ErrorKind.UPSTREAM_ERROR


class MalformedConnectionIdError(ConnectorError):
    """A ``connection_id`` that is not a well-formed identifier (a uuid4) and can key no record.

    The persistence boundary maps it to the same not-found outcome as a genuinely-absent record, so a
    door is no oracle for the id's shape.
    """

    # Deliberately indistinguishable from a genuinely-absent record (no id-shape oracle), so it shares NOT_FOUND.
    __tai_error_kind__ = ErrorKind.NOT_FOUND


class ConnectorClientRequiredError(ConnectorError):
    """A connector's sign-in needs a vendor app this deployment does not have.

    No vendor app is set and no client can be obtained from the connector's authorization server,
    so an administrator registers an app at the vendor and sets it as the connector's vendor app.
    """

    # A capability this deployment cannot serve until configured.
    __tai_error_kind__ = ErrorKind.UNAVAILABLE

    def __init__(self, connector_id: str, detail: str | None = None):
        """Build the error naming the ``connector_id`` that has no usable client, with an optional ``detail``."""
        message = f"connector {connector_id!r} has no vendor app: an administrator sets it on the connector"
        super().__init__(f"{message} ({detail})" if detail else message)
        self.connector_id = connector_id


class ConnectionRefusedByResolverError(ConnectorError):
    """The resolver refuses to hand out a connection; the message is the text the person reads.

    A connector no installed item ships, no connection for the principal, a connection in a refusing
    state, a ``many`` connector's choice not made or not the caller's, a setting naming a connection
    that is not shared.
    """

    # The caller named something it cannot use until a person acts (connect, reconnect, choose).
    __tai_error_kind__ = ErrorKind.BAD_INPUT
