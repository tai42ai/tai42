"""A fake kind the deployment loads only while its setting is on: a restart with the setting off drops the kind."""

from __future__ import annotations

import os

from tai42_contract.app import tai42_app

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import TRANSIENT_KIND, TRANSIENT_KIND_LOADED

if os.environ.get(TRANSIENT_KIND_LOADED) == "true":
    tai42_app.agent_kinds.register(ScriptedKind(TRANSIENT_KIND, credential_settings=[]))
