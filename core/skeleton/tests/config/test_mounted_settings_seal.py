"""A mounted server's settings are stored with no secret in plain text, and keep the markers nobody changed."""

from __future__ import annotations

from typing import Any

import pytest

from tai42_skeleton.config.secret_seal import ResolvedSecretError
from tai42_skeleton.connectors.store.mounted_settings_store import MountedServerSettings

from .fake_pipeline import FakeConfigStore, _service

MARKER = "!ENV ${TOKEN}"
VALUE = "tok-9f3a"


def _settings(word: str) -> MountedServerSettings:
    element: dict[str, Any] = {"name": "say", "config": {"word": word}}
    return MountedServerSettings.model_validate(
        {"connector_id": "acme", "sub_service": "mail", "extensions": {"send": [[element]]}}
    )


async def test_a_server_with_no_settings_stored_takes_a_marker_and_no_value_the_manifest_marks() -> None:
    store = FakeConfigStore(manifest={"mcp": [], "studio_plugins": [MARKER]}, env={"TOKEN": VALUE})
    seal = await _service(store)[0].mounted_settings_seal("a restore")

    assert seal(_settings(MARKER), None) == _settings(MARKER)
    with pytest.raises(ResolvedSecretError, match="would store in plain text the value of TOKEN") as refused:
        seal(_settings(VALUE), None)
    assert VALUE not in str(refused.value)


async def test_a_marker_nobody_changed_is_put_back_over_its_value() -> None:
    seal = await _service(FakeConfigStore(env={"TOKEN": VALUE}))[0].mounted_settings_seal("a restore")

    assert seal(_settings(VALUE), _settings(MARKER)) == _settings(MARKER)
    with pytest.raises(ResolvedSecretError, match="TOKEN"):
        seal(_settings(f"x{VALUE}"), _settings("!ENV x${TOKEN}y"))


async def test_a_sealed_write_keeps_the_servers_own_values() -> None:
    seal = await _service(FakeConfigStore(env={"TOKEN": VALUE}))[0].mounted_settings_seal("a restore")
    own = {"call_timeout_seconds": 600.0, "probe_timeout_seconds": 60.0, "schema_max_depth": 80}

    written = _settings(VALUE).model_copy(update=own)
    assert seal(written, _settings(MARKER)) == _settings(MARKER).model_copy(update=own)
