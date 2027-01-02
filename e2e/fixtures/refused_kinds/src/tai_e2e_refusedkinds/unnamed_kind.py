"""A kind whose item ships a connector its declaration does not name as its sign-in.

Its registration fails this import.
"""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai_e2e_refusedkinds.kind import RefusedKind

tai42_app.agent_kinds.register(RefusedKind("e2e-unnamed-kind", credential_settings=[]))
