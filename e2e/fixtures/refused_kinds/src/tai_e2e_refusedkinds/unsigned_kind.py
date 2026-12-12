"""A kind naming a sign-in fall-back setting and no sign-in connector: its registration fails this import."""

from __future__ import annotations

from tai42_contract.app import tai42_app

from tai_e2e_refusedkinds.kind import RefusedKind

tai42_app.agent_kinds.register(
    RefusedKind("e2e-unsigned-kind", credential_settings=[], signin_fallback_setting="E2E_UNSIGNED_FALLBACK")
)
