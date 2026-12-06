"""A connect-ask step registered on the connections facade, deciding from the connection what it does.

On a ``form`` connection of the sign-in kind's connector whose ``token`` field reads one of the markers,
the step holds the ask, faults, or withdraws the ask before the completion answers it; on every other
connection it has nothing to do. Registered at import, so every boot and reload registers it again.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app
from tai42_contract.connectors import ConnectAsk, ConnectAskHold, ConnectionRecord
from tai42_skeleton.operations.interactions import cancel_interaction

from tai42_e2e_fixtures.connect_ask_markers import FAULTING_TOKEN, HOLD_TEXT, HOLDING_TOKEN, WITHDRAWING_TOKEN
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR


async def connect_ask_step(record: ConnectionRecord, ask: ConnectAsk) -> None:
    """Hold, fault or withdraw where the connection's ``token`` says so; else nothing."""
    token = record.config_values.get("token")
    if record.connector_id != SIGNIN_CONNECTOR or token is None:
        return
    marker = token.get_secret_value()
    if marker == HOLDING_TOKEN:
        raise ConnectAskHold(HOLD_TEXT)
    if marker == FAULTING_TOKEN:
        raise RuntimeError("the fake connect-ask step faulted")
    if marker == WITHDRAWING_TOKEN:
        await cancel_interaction(ask.ask_id)


tai42_app.connectors.register_connect_ask_step(connect_ask_step)
