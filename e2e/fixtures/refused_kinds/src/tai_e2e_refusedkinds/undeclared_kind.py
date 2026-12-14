"""A kind naming a sign-in fall-back setting its item does not declare: its registration fails this import."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai_e2e_refusedkinds.kind import RefusedKind

tai42_app.agent_kinds.register(
    RefusedKind(
        "e2e-undeclared-kind",
        credential_settings=[],
        signin_connector="e2e_undeclared_signin",
        signin_fallback_setting="E2E_UNDECLARED_FALLBACK",
    )
)
