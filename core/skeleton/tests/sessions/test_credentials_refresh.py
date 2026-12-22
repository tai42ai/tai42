"""A credentials refresh between turns whose session's own identity cannot be bound: an ``error``, nothing more."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.agent_kinds import ConnectionEntries, ConnectionsSetting

from tai42_skeleton.sessions.actor import engine
from tai42_skeleton.sessions.actor.engine import refresh_credentials
from tai42_skeleton.sessions.actor.held import Hold

from .conftest import OWN_KEY_UNBOUND, held_session

pytestmark = pytest.mark.usefixtures("execution_gate_on", "bound_app")


async def test_a_refresh_whose_own_key_is_disabled_writes_the_engine_door_s_bind_text_and_goes_on(
    ac_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ac_env.add_policy("k-open", scopes=["sessions"], policy_data={"disabled": True, KEY_FINGERPRINT_CLAIM: "fp-open"})
    placed: list[object] = []
    kind = SimpleNamespace(
        credential_settings=(),
        signin_connector=None,
        connections_setting=ConnectionsSetting(name="SCRIPTED_LINKS", entries=ConnectionEntries),
        place_credentials=placed.append,
    )
    held = held_session(Hold("token-s-1"), kind=kind, record=SimpleNamespace(key="k-open", owner="usr-alice"))
    held.credentials_due = datetime.now(UTC)
    written: list[tuple[int, str, str]] = []

    async def write_error(held: Any, number: int, code: str, message: str) -> None:
        written.append((number, code, message))

    monkeypatch.setattr(engine, "write_error", write_error)

    await refresh_credentials(held, cast(Any, None))

    assert written == [(0, "credential_unresolved", OWN_KEY_UNBOUND)]
    assert held.credentials_due is None
    assert placed == []
