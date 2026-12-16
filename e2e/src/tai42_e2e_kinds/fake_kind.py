"""The fake kind: one credential setting, a connections setting, no connector, the scripted engine."""

from __future__ import annotations

from tai42_contract.agent_kinds import ConnectionEntries, ConnectionsSetting
from tai42_contract.app import tai42_app

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import FAKE_KIND, FAKE_KIND_CONNECTIONS_SETTING, FAKE_KIND_SETTING

tai42_app.agent_kinds.register(
    ScriptedKind(
        FAKE_KIND,
        credential_settings=[FAKE_KIND_SETTING],
        connections_setting=ConnectionsSetting(name=FAKE_KIND_CONNECTIONS_SETTING, entries=ConnectionEntries),
    )
)
