"""A kind naming as its sign-in a connector another item ships: its registration fails this import."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai42_e2e_kinds.engine import ScriptedKind
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR, UNSHIPPED_KIND

tai42_app.agent_kinds.register(ScriptedKind(UNSHIPPED_KIND, credential_settings=[], signin_connector=SIGNIN_CONNECTOR))
