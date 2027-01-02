"""The connection steps a connector's plugin registers: what it does as a connection is made and let go of."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr

from tai42_contract.connectors.models import ConnectionRecord


class Account(BaseModel):
    """The account a credential belongs to: its ``identity`` at the service, and plaintext facts of it by key.

    ``identity`` is ``None`` where the service gives none.
    """

    model_config = ConfigDict(extra="forbid")

    identity: str | None = None
    details: dict[str, str] = Field(default_factory=dict)


class ExternalCredential(BaseModel):
    """What an ``external`` way's flow yields: the credential, and the account it belongs to.

    ``fields`` are kept beside the values of the way's own fields. The credential is served to
    ``expires_at`` where it has one.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    access_token: SecretStr | None = None
    expires_at: AwareDatetime | None = None
    fields: dict[str, SecretStr] = Field(default_factory=dict)
    account: Account


class StepRefusal(Exception):  # noqa: N818 - a public name plugin authors raise: a step's refusal in the person's words
    """Raised by a step to refuse the act; ``text`` is what the person reads, and nothing is written."""

    def __init__(self, text: str) -> None:
        """Refuse the act with ``text``."""
        super().__init__(text)
        self.text = text


#: ``verify(way, fields)``: at a ``form`` connect or reconnect, once the fields of the way of id
#: ``way`` are validated. It may answer the account, or refuse by :class:`StepRefusal`.
VerifyStep = Callable[[str, Mapping[str, SecretStr]], Awaitable[Account | None]]

#: ``exchange(code, extras, values, account)``: at an ``external`` flow's completion. ``code`` and
#: ``extras`` are what the way's page ended the flow with, ``values`` the way's fields as the person
#: filled them, ``account`` the record's at a reconnect. It may refuse by :class:`StepRefusal`.
ExchangeStep = Callable[
    [str, Mapping[str, str], Mapping[str, SecretStr], Account | None], Awaitable[ExternalCredential]
]

#: ``after_connect(connection)``: at every connect and reconnect, before the write, with the
#: connection as it will be written. Its answer is merged into the connection's ``details``; it may
#: refuse by :class:`StepRefusal`.
AfterConnectStep = Callable[[ConnectionRecord], Awaitable[Mapping[str, str] | None]]

#: ``revoke(connection)``: where the platform lets go of a connection, with its credential. A return is
#: the credential revoked, or ``skipped`` where it answers so; a raise is a revocation that failed.
RevokeStep = Callable[[ConnectionRecord], Awaitable[Literal["skipped"] | None]]

#: ``check_connection_settings(settings)``: at a write of a connection's own settings, with the
#: ``connection_settings`` made of them. It refuses by ``ValueError``, whose text the person reads.
CheckConnectionSettings = Callable[[Any], None]


@dataclass(frozen=True)
class ConnectionSteps:
    """The steps of one connector, each optional but ``exchange`` where the connector has an ``external`` way.

    ``connection_settings`` is the shape of what one of its connections may set for itself; without it a
    connection has no settings of its own. ``check_connection_settings`` holds the rules the shape cannot.
    """

    verify: VerifyStep | None = None
    exchange: ExchangeStep | None = None
    after_connect: AfterConnectStep | None = None
    revoke: RevokeStep | None = None
    connection_settings: type[BaseModel] | None = None
    check_connection_settings: CheckConnectionSettings | None = None
