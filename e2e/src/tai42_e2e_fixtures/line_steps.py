"""The connection steps of the line channel's connector, and what the harness steers and reads a line by.

A line is told by its key: :func:`line_identity` names the account of one. Importing this registers nothing: the
item's module registers :data:`LINE_CONNECTION_STEPS`.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from typing import Final

from pydantic import SecretStr
from tai42_contract.connectors import ConnectionRecord, ResolvedConnection
from tai42_contract.connectors.steps import Account, ConnectionSteps, StepRefusal

from tai42_e2e_fixtures.fingerprint import fingerprint
from tai42_e2e_fixtures.probe_record import push_probe_record, read_probe_records
from tai42_e2e_kinds.names import LINE_CONNECTOR, LINE_DETAIL, LINE_FIELD

#: The line key the ``verify`` step refuses, and what the person reads after the service's name.
VERIFY_REFUSED_KEY: Final[str] = "refused-at-verify"
VERIFY_REFUSAL: Final[str] = "no line has this key"

#: The line key whose ``verify`` the service does not answer, and the text of a call it does not answer.
VERIFY_UNREACHABLE_KEY: Final[str] = "unreachable-at-verify"
UNREACHABLE_TEXT: Final[str] = "the fake service does not answer"

#: A text holding this mark is refused at its send as the service refuses a credential, in these words.
REFUSED_SEND_MARK: Final[str] = "refuses-the-line"
SEND_REFUSAL: Final[str] = "the line's key is no longer taken"

#: A text holding this mark is refused at its send for its recipient, the line's key standing, in these words.
REFUSED_RECIPIENT_MARK: Final[str] = "refuses-the-recipient"
RECIPIENT_REFUSAL: Final[str] = "the line may not write to this recipient"

#: The door event that takes the line it names out of use, and what is written on the line's connection.
OUT_OF_USE_EVENT: Final[str] = "line_out_of_use"
OUT_OF_USE_TEXT: Final[str] = f"the service reported {OUT_OF_USE_EVENT}: the line was closed"

#: The probe's answers that are no refusal: the key stands, and the service cannot tell. Any other is the refusal's
#: text; a line with no answer stands.
PROBE_STANDS: Final[str] = "stands"
PROBE_UNREACHABLE: Final[str] = "unreachable"


def line_identity(line_key: str) -> str:
    """The account identity of the line whose key is ``line_key``."""
    return f"line-{fingerprint(line_key)}"


def line_name(account: str) -> str:
    """The value of :data:`~tai42_e2e_kinds.names.LINE_DETAIL` on the connection of the line ``account``."""
    return f"Line {account}"


def after_connect_key(account: str) -> str:
    """The probe key each ``after_connect`` run on the line ``account`` is recorded under."""
    return f"after_connect:{LINE_CONNECTOR}:{account}"


def probe_answer_key(account: str) -> str:
    """The probe key ``e2e_record`` pushes the probe's answers on the line ``account`` under; the last one counts."""
    return f"probe_answer:{LINE_CONNECTOR}:{account}"


def probe_read_key(account: str) -> str:
    """The probe key each read the probe makes of the line ``account`` is recorded under, with the time it was made."""
    return f"probe_read:{LINE_CONNECTOR}:{account}"


def tool_credential_key(account: str) -> str:
    """The probe key the tool item records the credential it was handed for the line ``account`` under."""
    return f"tool_credential:{LINE_CONNECTOR}:{account}"


async def _verify(way: str, fields: Mapping[str, SecretStr]) -> Account:
    line_key = fields[LINE_FIELD].get_secret_value()
    if line_key == VERIFY_REFUSED_KEY:
        raise StepRefusal(VERIFY_REFUSAL)
    if line_key == VERIFY_UNREACHABLE_KEY:
        raise ConnectionError(UNREACHABLE_TEXT)
    return Account(identity=line_identity(line_key))


async def _after_connect(connection: ConnectionRecord) -> dict[str, str]:
    account = connection.account_identity
    assert account is not None  # the connector's one way names the line
    credential = fingerprint(connection.config_values[LINE_FIELD].get_secret_value())
    await push_probe_record(
        after_connect_key(account), {"connection_id": connection.connection_id, "credential": credential}
    )
    return {LINE_DETAIL: line_name(account)}


async def _revoke(connection: ConnectionRecord) -> None:
    return None


async def probe_refusal(connection: ResolvedConnection) -> str | None:
    """The probe's read of one line: the refusal the harness left as its answer, ``None`` where the key stands."""
    account = connection.account_identity
    assert account is not None  # the connector's one way names the line
    await push_probe_record(
        probe_read_key(account), {"connection_id": connection.id, "pid": os.getpid(), "at": time.time()}
    )
    answers = await read_probe_records(probe_answer_key(account))
    answer = answers[-1]["value"] if answers else PROBE_STANDS
    if answer == PROBE_UNREACHABLE:
        raise ConnectionError(UNREACHABLE_TEXT)
    return None if answer == PROBE_STANDS else answer


LINE_CONNECTION_STEPS: Final = ConnectionSteps(verify=_verify, after_connect=_after_connect, revoke=_revoke)
