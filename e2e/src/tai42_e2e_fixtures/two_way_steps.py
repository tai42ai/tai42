"""The connection steps of the two-way channel's connector, and what the harness steers and reads an account by.

An account's key names it (:func:`account_key`), so either way of connecting answers the same account. The sign-up
page ends its flow with a code and the two extras, and ``exchange`` makes the credential and the account of the
extras. Importing this registers nothing: the item's module registers :data:`TWO_WAY_CONNECTION_STEPS`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from pydantic import SecretStr
from tai42_contract.connectors import ConnectionRecord
from tai42_contract.connectors.steps import Account, ConnectionSteps, ExternalCredential, StepRefusal

from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.probe_record import push_probe_record
from tai42_e2e_kinds.names import TWO_WAY_CHANNEL_CONNECTOR, TWO_WAY_FIELD, TWO_WAY_SIGNUP_FIELD

#: The extras the sign-up page ends the flow with beside its code.
ACCOUNT_EXTRA: Final[str] = "account"
KEY_EXTRA: Final[str] = "account_key"

#: The account refused on either way once its credential is in hand, and what the person reads.
EXCHANGE_REFUSED_ACCOUNT: Final[str] = "in-use-elsewhere"
EXCHANGE_REFUSAL: Final[str] = "this account is still in use in the service's own app"

#: What the person reads of a pasted key that names no account.
UNKNOWN_KEY_REFUSAL: Final[str] = "no account has this key"

_KEY_PREFIX: Final = "key-of-"


def account_key(account: str) -> str:
    """The key of ``account``: its credential on either way."""
    return f"{_KEY_PREFIX}{account}"


def exchange_key(account: str) -> str:
    """The probe key each ``exchange`` for ``account`` is recorded under, before its account is judged."""
    return f"exchange:{TWO_WAY_CHANNEL_CONNECTOR}:{account}"


def after_connect_key(account: str) -> str:
    """The probe key each ``after_connect`` run on ``account`` is recorded under."""
    return f"after_connect:{TWO_WAY_CHANNEL_CONNECTOR}:{account}"


def _account(identity: str) -> Account:
    """The account read under its credential; the one in use elsewhere is refused."""
    if identity == EXCHANGE_REFUSED_ACCOUNT:
        raise StepRefusal(EXCHANGE_REFUSAL)
    return Account(identity=identity)


async def _verify(way: str, fields: Mapping[str, SecretStr]) -> Account:
    prefix, _, identity = fields[TWO_WAY_FIELD].get_secret_value().partition(_KEY_PREFIX)
    if prefix or not identity:
        raise StepRefusal(UNKNOWN_KEY_REFUSAL)
    return _account(identity)


async def _exchange(
    code: str, extras: Mapping[str, str], values: Mapping[str, SecretStr], account: Account | None
) -> ExternalCredential:
    identity, key = extras[ACCOUNT_EXTRA], SecretStr(extras[KEY_EXTRA])
    await push_probe_record(exchange_key(identity), {"code": code, "credential": fingerprint(key.get_secret_value())})
    return ExternalCredential(fields={TWO_WAY_FIELD: key}, account=_account(identity))


async def _after_connect(connection: ConnectionRecord) -> None:
    account = connection.account_identity
    assert account is not None  # either way of connecting names the account
    values = connection.config_values
    pin = values.get(TWO_WAY_SIGNUP_FIELD)
    await push_probe_record(
        after_connect_key(account),
        {
            "connection_id": connection.connection_id,
            "field": TWO_WAY_FIELD,
            "credential": fingerprint(values[TWO_WAY_FIELD].get_secret_value()),
            "setup_pin": None if pin is None else fingerprint(pin.get_secret_value()),
        },
    )


async def _revoke(connection: ConnectionRecord) -> None:
    return None


TWO_WAY_CONNECTION_STEPS: Final = ConnectionSteps(
    verify=_verify, exchange=_exchange, after_connect=_after_connect, revoke=_revoke
)
