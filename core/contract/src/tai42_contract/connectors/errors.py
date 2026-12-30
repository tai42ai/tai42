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


class ConnectionSealMismatchError(ConnectorError):
    """A connection whose stored facts disagree with the secrets sealed beside them; it is never served."""

    def __init__(self, connection_id: str):
        """Build the error naming the ``connection_id`` whose row is refused."""
        super().__init__(f"connection {connection_id}: its stored facts disagree with its sealed secrets; refused")
        self.connection_id = connection_id


class ConnectorOutOfReachError(ConnectorError):
    """The principal may not use the connector named: to them it is not there."""

    __tai_error_kind__ = ErrorKind.NOT_FOUND

    def __init__(self, connector_id: str):
        """Refuse the connector ``connector_id``."""
        super().__init__(f"connector {connector_id} is not yours or does not exist")
        self.connector_id = connector_id


class ConnectorClientRequiredError(ConnectorError):
    """A connector's sign-in needs client credentials nobody has set and the sign-in service gives none.

    ``who`` sets them on the connector: the words the text names them by.
    """

    # A capability this deployment cannot serve until configured.
    __tai_error_kind__ = ErrorKind.UNAVAILABLE

    def __init__(self, connector_id: str, *, issuer: str, who: str, detail: str | None = None):
        """Build the error of ``connector_id``'s sign-in at ``issuer``, with an optional ``detail``."""
        message = f"the sign-in at {issuer} needs client credentials: {who} sets them on the connector"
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
