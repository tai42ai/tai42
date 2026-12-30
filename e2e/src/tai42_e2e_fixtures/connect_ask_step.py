"""A connect-ask step registered on the connections facade, deciding from the connection what it does.

On a ``form`` connection whose ``token`` field reads one of the markers, whatever its connector, the step
holds the ask, asks the person's word until they have said yes, faults, or withdraws the ask before the
completion answers it; on every other connection it has nothing to do. Registered at import, so every
boot and reload registers it again.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectAsk, ConnectAskConfirm, ConnectAskHold, ConnectionRecord
from tai42_skeleton.operations.interactions import cancel_interaction

from tai42_e2e_fixtures.connect_ask_markers import (
    CONFIRM_TEXT,
    CONFIRMING_TOKEN,
    FAULTING_TOKEN,
    HOLD_TEXT,
    HOLDING_TOKEN,
    WITHDRAWING_TOKEN,
)


async def connect_ask_step(record: ConnectionRecord, ask: ConnectAsk) -> None:
    """Hold, ask, fault or withdraw where the connection's ``token`` says so; else nothing."""
    token = record.config_values.get("token")
    if token is None:
        return
    marker = token.get_secret_value()
    if marker == HOLDING_TOKEN:
        raise ConnectAskHold(HOLD_TEXT)
    if marker == CONFIRMING_TOKEN and not ask.confirm:
        raise ConnectAskConfirm(CONFIRM_TEXT)
    if marker == FAULTING_TOKEN:
        raise RuntimeError("the fake connect-ask step faulted")
    if marker == WITHDRAWING_TOKEN:
        await cancel_interaction(ask.ask_id)


tai42_app.connectors.register_connect_ask_step(connect_ask_step)
