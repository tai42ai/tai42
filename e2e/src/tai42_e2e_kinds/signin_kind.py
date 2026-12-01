"""The fake kind with a connector: its item ships the connector its declaration names as its sign-in."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, SIGNIN_FALLBACK_SETTING, SIGNIN_KIND

tai42_app.agent_kinds.register(
    ScriptedKind(
        SIGNIN_KIND,
        credential_settings=[],
        signin_connector=SIGNIN_CONNECTOR,
        signin_fallback_setting=SIGNIN_FALLBACK_SETTING,
    )
)
