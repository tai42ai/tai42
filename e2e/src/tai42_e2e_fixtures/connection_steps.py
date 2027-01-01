"""The connection steps of the fake channel item's connector, each deciding by the account it is given.

The page of the ``external`` way ends the flow with the account as its code, and ``exchange`` makes the
credential of it: an access token without an expiry, unless the account's name starts with one of the two below
that say otherwise; the ``form`` way's one field is the account, and ``verify`` names it. An account of one of the
names below is refused at its step; an account whose name starts with :data:`RACING_ACCOUNT` is held before its
write until two connects of it have come that far; every other is connected. ``revoke`` answers by what the
account's name starts with. A connection may set two marks of its own, the low one not above the high one.
Importing this registers nothing: the item's module registers :data:`CONNECTION_STEPS`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential, StepRefusal

from tai42_e2e_fixtures.probe_record import push_probe_record, read_probe_records
from tai42_e2e_kinds.names import EXTERNAL_CONNECTOR, EXTERNAL_FORM_FIELD
from tai42_e2e_waiting import wait_for_async

#: The account the ``verify`` step refuses, and what the person reads after the service's name.
VERIFY_REFUSED_ACCOUNT: Final = "refused-at-verify"
VERIFY_REFUSAL: Final = "no such account"

#: The account the ``verify`` step accepts and names no account for.
UNNAMED_ACCOUNT: Final = "unnamed"

#: The detail the ``verify`` step answers of an account it names, whose value is that account.
VERIFIED_DETAIL: Final = "verified"

#: The account the ``exchange`` step refuses, and what the person reads.
EXCHANGE_REFUSED_ACCOUNT: Final = "refused-at-exchange"
EXCHANGE_REFUSAL: Final = "this account may not be connected"

#: What the name of an account starts with whose credential is a field alone, with no access token.
FIELD_ALONE_ACCOUNT: Final = "keyed-"

#: What the name of an account starts with whose access token has an expiry, an hour from its connect.
EXPIRING_ACCOUNT: Final = "expiring-"

#: The account the ``after_connect`` step refuses, and what the person reads after the service's name.
AFTER_CONNECT_REFUSED_ACCOUNT: Final = "refused-after-connect"
AFTER_CONNECT_REFUSAL: Final = "this account answers no messages"

#: What the name of an account starts with whose connects wait for each other before their writes.
RACING_ACCOUNT: Final = "racing-"

#: What the name of an account starts with whose ``revoke`` answers ``skipped``.
REVOKE_SKIPPED_ACCOUNT: Final = "kept-"

#: What the name of an account starts with whose ``revoke`` raises, and the cause it raises.
REVOKE_FAILED_ACCOUNT: Final = "unreachable-"
REVOKE_FAILURE: Final = "the fake service does not answer"

#: What a person reads who sets a connection's low mark above its high one.
MARKS_REFUSAL: Final = "low_mark is above high_mark"

# How long a racing connect waits for the other one, in seconds.
_RACE_SECONDS_MAX = 30.0


def after_connect_key(account: str) -> str:
    """The probe key each ``after_connect`` run on ``account`` that is not refused is recorded under."""
    return f"after_connect:{account}"


def revoke_key(account: str) -> str:
    """The probe key each ``revoke`` run on ``account`` is recorded under, whatever it answers."""
    return f"revoke:{account}"


def _account_of(connection: ConnectionRecord) -> str:
    """The account ``connection``'s credential is of: a re-made one keeps the identity it had."""
    if connection.access_token is not None:
        return connection.access_token.get_secret_value()
    return connection.config_values[EXTERNAL_FORM_FIELD].get_secret_value()


async def _verify(way: str, fields: Mapping[str, SecretStr]) -> Account | None:
    account = fields[EXTERNAL_FORM_FIELD].get_secret_value()
    if account == VERIFY_REFUSED_ACCOUNT:
        raise StepRefusal(VERIFY_REFUSAL)
    if account == UNNAMED_ACCOUNT:
        return None
    return Account(identity=account, details={VERIFIED_DETAIL: account})


async def _exchange(
    code: str, extras: Mapping[str, str], values: Mapping[str, SecretStr], account: Account | None
) -> ExternalCredential:
    if code == EXCHANGE_REFUSED_ACCOUNT:
        raise StepRefusal(EXCHANGE_REFUSAL)
    named = Account(identity=code)
    if code.startswith(FIELD_ALONE_ACCOUNT):
        return ExternalCredential(fields={EXTERNAL_FORM_FIELD: SecretStr(code)}, account=named)
    expires_at = datetime.now(UTC) + timedelta(hours=1) if code.startswith(EXPIRING_ACCOUNT) else None
    return ExternalCredential(access_token=SecretStr(code), expires_at=expires_at, account=named)


async def _after_connect(connection: ConnectionRecord) -> None:
    account = _account_of(connection)
    if account == AFTER_CONNECT_REFUSED_ACCOUNT:
        raise StepRefusal(AFTER_CONNECT_REFUSAL)
    key = after_connect_key(account)
    await push_probe_record(key, {"connection_id": connection.connection_id})
    if account.startswith(RACING_ACCOUNT):

        async def both_came() -> bool:
            return len(await read_probe_records(key)) >= 2

        await wait_for_async(
            both_came, deadline=_RACE_SECONDS_MAX, interval=0.05, message=f"one connect alone of {account} came"
        )


async def _revoke(connection: ConnectionRecord) -> Literal["skipped"] | None:
    account = _account_of(connection)
    standing = [each.connection_id for each in await tai42_app.connectors.list_connections(EXTERNAL_CONNECTOR)]
    await push_probe_record(
        revoke_key(account),
        {"connection_id": connection.connection_id, "stands": connection.connection_id in standing},
    )
    if account.startswith(REVOKE_FAILED_ACCOUNT):
        raise RuntimeError(REVOKE_FAILURE)
    return "skipped" if account.startswith(REVOKE_SKIPPED_ACCOUNT) else None


class ExternalConnectionOwn(BaseModel):
    """What one connection of the fake channel item's connector sets for itself."""

    model_config = ConfigDict(extra="forbid")

    low_mark: int | None = Field(default=None, gt=0, description="The connection's low mark.")
    high_mark: int | None = Field(default=None, gt=0, description="The connection's high mark.")


def _check_marks(own: ExternalConnectionOwn) -> None:
    if own.low_mark is not None and own.high_mark is not None and own.low_mark > own.high_mark:
        raise ValueError(MARKS_REFUSAL)


CONNECTION_STEPS: Final = ConnectionSteps(
    verify=_verify,
    exchange=_exchange,
    after_connect=_after_connect,
    revoke=_revoke,
    connection_settings=ExternalConnectionOwn,
    check_connection_settings=_check_marks,
)
