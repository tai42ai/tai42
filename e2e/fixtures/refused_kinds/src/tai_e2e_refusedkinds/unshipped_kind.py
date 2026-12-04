"""A kind naming as its sign-in a connector another plugin ships: its registration fails this import."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_e2e_kinds.names import SIGNIN_CONNECTOR
from tai_e2e_refusedkinds.kind import RefusedKind

tai42_app.agent_kinds.register(
    RefusedKind("e2e-unshipped-kind", credential_settings=[], signin_connector=SIGNIN_CONNECTOR)
)
