"""Soft config reload: env refresh into the process and dropping keys removed at source."""

from __future__ import annotations

import asyncio
import logging
import re

import pytest

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest

from ...config.fake_pipeline import FakeConfigStore
from ...connectors import mcp_fakes
from ...connectors.credential_path import as_the_owner
from ._credential_app import DOORS, AppHarness, bound


def test_reload_config_refreshes_env_and_reinitializes(monkeypatch):
    import os

    from tai42_kit.clients.base import current_client_epoch

    from tai42_skeleton.app.reload_gate import reload_gate

    captured_env = {"NEW_KEY": "v1", "OTHER": "v2"}

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            monkeypatch.setattr(app.config.config_manager, "read_env", lambda: captured_env)
            monkeypatch.setattr(app.config.config_manager, "read_manifest", dict)

            before = current_client_epoch()
            # Driven through the reload gate, as production does (the body awaited on the
            # serving loop): a fresh epoch is built under the refreshed env and swapped in.
            out = await reload_gate.run(app.admin.reload_config, reimports=True)
            assert out == {"status": "ok", "env_keys": 2, "awaiting_respawn": []}
            # Env refreshed into the process environment.
            assert os.environ["NEW_KEY"] == "v1"
            assert os.environ["OTHER"] == "v2"
            # Reinitialized: the client epoch advanced (a fresh serving epoch swapped in).
            assert current_client_epoch() == before + 1

    try:
        asyncio.run(run())
    finally:
        os.environ.pop("NEW_KEY", None)
        os.environ.pop("OTHER", None)


def test_reload_config_drops_env_keys_removed_from_source(monkeypatch):
    import os

    from tai42_skeleton.app.reload_gate import reload_gate

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            monkeypatch.setattr(app.config.config_manager, "read_manifest", dict)

            monkeypatch.setattr(app.config.config_manager, "read_env", lambda: {"K1_RC": "a", "K2_RC": "b"})
            await reload_gate.run(app.admin.reload_config, reimports=True)
            assert os.environ["K1_RC"] == "a"
            assert os.environ["K2_RC"] == "b"

            # K2 removed from the source env: the next reload must drop it, not
            # leave it lingering as stale config.
            monkeypatch.setattr(app.config.config_manager, "read_env", lambda: {"K1_RC": "a"})
            await reload_gate.run(app.admin.reload_config, reimports=True)
            assert os.environ["K1_RC"] == "a"
            assert "K2_RC" not in os.environ

    try:
        asyncio.run(run())
    finally:
        os.environ.pop("K1_RC", None)
        os.environ.pop("K2_RC", None)


def test_reload_config_without_a_stored_env_builds_on_an_empty_one(monkeypatch):
    from tai42_kit.clients.base import current_client_epoch

    from tai42_skeleton.app.reload_gate import reload_gate

    def never_written() -> dict[str, str]:
        raise FileNotFoundError("Env file not found: .env")

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            monkeypatch.setattr(app.config.config_manager, "read_env", never_written)
            monkeypatch.setattr(app.config.config_manager, "read_manifest", dict)
            before = current_client_epoch()
            out = await reload_gate.run(app.admin.reload_config, reimports=True)
            assert out == {"status": "ok", "env_keys": 0, "awaiting_respawn": []}
            assert current_client_epoch() == before + 1

    asyncio.run(run())


# -- a handed config the server cannot start with is refused by its build --------------------------


@pytest.mark.parametrize(
    ("manifest", "env", "cause"),
    [
        (
            {"default_routers": "none", "tools": [{"title": "absent", "module": "tai42_absent_plugin"}]},
            {},
            "tools plugin 'tai42_absent_plugin' failed to import: Cannot find module tai42_absent_plugin;",
        ),
        (
            {"default_routers": "none"},
            {"ACCESS_CONTROL_OLD_FLAG": "true"},
            "stored env: unknown setting(s) under an owned env prefix: ACCESS_CONTROL_OLD_FLAG",
        ),
    ],
    ids=["a plugin the server does not have", "a stored key no settings group accepts"],
)
@pytest.mark.usefixtures("process_env_restored")
def test_a_reload_from_a_config_the_server_cannot_start_with_is_discarded(manifest, env, cause):
    from tai42_skeleton.app.discarded_build import is_discarded_build_failure
    from tai42_skeleton.app.epoch import current_epoch
    from tai42_skeleton.app.reload_gate import reload_gate
    from tai42_skeleton.config.deployment_env import DeploymentOwnership

    async def run():
        async with app.app_context(Manifest.model_validate({})):
            live, live_manifest = current_epoch(), app.admin.live_manifest
            with pytest.raises(Exception, match=re.escape(cause)) as refused:
                await reload_gate.run(
                    lambda: app.admin.reload_from(
                        env, lambda: Manifest.model_validate(manifest), ownership=DeploymentOwnership()
                    ),
                    reimports=True,
                )
            assert is_discarded_build_failure(refused.value)
            assert current_epoch() is live
            assert app.admin.live_manifest == live_manifest

    asyncio.run(run())


@pytest.mark.usefixtures("process_env_restored")
def test_a_replaced_manifest_naming_a_plugin_the_server_does_not_have_is_refused_and_not_stored(monkeypatch):
    stored = {"default_routers": "none"}
    store = FakeConfigStore(manifest=dict(stored))
    document = {"default_routers": "none", "tools": [{"title": "absent", "module": "tai42_absent_plugin"}]}

    refusal = _refused_write(monkeypatch, store, lambda service: service.apply_replace(document))

    assert refusal.startswith(
        "the server cannot start with this config: tools plugin 'tai42_absent_plugin' failed to import: "
        "Cannot find module tai42_absent_plugin"
    )
    assert store.manifest == stored
    assert store.persisted == []


@pytest.mark.usefixtures("process_env_restored")
def test_a_manifest_write_beside_a_stored_key_no_settings_group_accepts_is_refused_and_not_stored(monkeypatch):
    stored = {"default_routers": "none"}
    store = FakeConfigStore(manifest=dict(stored), env={"ACCESS_CONTROL_OLD_FLAG": "true"})

    refusal = _refused_write(
        monkeypatch, store, lambda service: service.apply_change(lambda document: document.update(mcp=[]))
    )

    assert refusal.startswith(
        "the server cannot start with this config: stored env: unknown setting(s) under an owned env prefix: "
        "ACCESS_CONTROL_OLD_FLAG"
    )
    assert store.manifest == stored
    assert store.persisted == []


def _refused_write(monkeypatch, store, write) -> str:
    """Drive ``write`` on the running app's config service over ``store``; the refusal, the live generation kept."""
    from tai42_skeleton.app.epoch import current_epoch
    from tai42_skeleton.config.errors import UnstartableConfigError
    from tai42_skeleton.config.service.service import ConfigService

    async def run() -> str:
        async with app.app_context(Manifest.model_validate({})):
            monkeypatch.setattr(app, "_config_manager", store)
            live, live_manifest = current_epoch(), app.admin.live_manifest
            with pytest.raises(UnstartableConfigError) as refused:
                await write(ConfigService.from_app())
            assert current_epoch() is live
            assert app.admin.live_manifest == live_manifest
            return str(refused.value)

    return asyncio.run(run())


# -- a reload binds no principal and resolves no credential ---------------------------------------
#
# A managed OAuth entry, booted and then reloaded through each of the two doors that rebuild an
# epoch; see ``_credential_app``. The build lists with no principal bound.


@pytest.mark.parametrize("door", DOORS)
def test_a_reload_resolves_no_credential_and_leaves_a_protected_entry_unbound(monkeypatch, path, door, caplog):
    harness = AppHarness(monkeypatch, path)
    other = harness.other_connection("connected")
    path.connect(expires_in=-5)
    path.mcp.reset(mcp_fakes.bearer_only("at-old", "at-new"))
    path.token_endpoint()

    async def run():
        async with app.app_context(harness.manifest()):
            await harness.reload(door)
            for title in (harness.title, other):
                assert not bound(title)
                assert app._failed_mcps[title]["category"] == "auth"
            assert app._failed_mcps[harness.title]["message"] == (
                f"{harness.title} needs a connection of connector acme: its tools are listed inside a connect, "
                "a reconnect or a sub-services act of it"
            )

    asyncio.run(run())
    assert (path.store.usable_reads, path.loads, path.locks, path.token_requests, path.store.writes) == (0, 0, 0, 0, 0)
    assert path.stored().refresh_token.get_secret_value() == "rt-old"


@pytest.mark.parametrize("door", DOORS)
def test_an_entry_that_fails_the_server_check_is_not_resolved(monkeypatch, path, door, caplog):
    harness = AppHarness(monkeypatch, path)
    forged = harness.forged()
    path.connect(expires_in=-5)
    path.mcp.reset(mcp_fakes.bearer_only("at-old", "at-new"))
    path.token_endpoint()

    async def run():
        async with app.app_context(harness.manifest()):
            await harness.reload(door)
            assert forged.title in app._failed_mcps

    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.connectors.token_injection"):
        asyncio.run(run())
    assert path.loads == 0
    assert path.token_requests == 0
    assert path.mcp.authorizations
    assert set(path.mcp.authorizations) == {None}
    assert any(record.levelno == logging.ERROR and forged.title in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("door", DOORS)
def test_a_server_that_lists_without_a_credential_causes_no_refresh_and_no_write(monkeypatch, path, door):
    from tai42_kit.clients.impl.mcp import FastMCPClient

    from tai42_skeleton.connectors.token_injection import call_with_auth

    harness = AppHarness(monkeypatch, path)
    path.connect()
    path.mcp.reset(mcp_fakes.anonymous)
    path.token_endpoint()

    async def run():
        async with app.app_context(harness.manifest()):
            # Called by the owner with a fresh token, then reloaded; idle until the token expires; reloaded twice.
            result = await as_the_owner(call_with_auth(path.entry, "http", "ping", {}, FastMCPClient()))
            assert not result.isError
            await harness.reload(door)
            path.connect(expires_in=-5)
            writes_before = path.store.writes
            await harness.reload(door)
            await harness.reload(door)
            assert bound(harness.title)
            assert path.store.writes == writes_before

    asyncio.run(run())
    assert path.token_requests == 0
