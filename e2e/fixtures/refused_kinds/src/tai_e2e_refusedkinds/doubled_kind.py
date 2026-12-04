"""A kind naming one setting twice — its sign-in fall-back among its credential settings: its registration fails."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai_e2e_refusedkinds.kind import RefusedKind

tai42_app.agent_kinds.register(
    RefusedKind("e2e-doubled-kind", credential_settings=["E2E_DOUBLED_KEY"], signin_fallback_setting="E2E_DOUBLED_KEY")
)
