"""A kind naming one setting twice — its sign-in fall-back among its credential settings: its registration fails."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import DOUBLED_KIND, DOUBLED_SETTING

tai42_app.agent_kinds.register(
    ScriptedKind(DOUBLED_KIND, credential_settings=[DOUBLED_SETTING], signin_fallback_setting=DOUBLED_SETTING)
)
