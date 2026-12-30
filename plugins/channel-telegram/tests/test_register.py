"""Registration side-effects: importing the register module — and ONLY it — registers the channel, its
routes, its connector's steps, the start's one requirement and the probe."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys

import pytest
from tai42_kit.settings import NotConfiguredError, reset_all_settings

from tai42_channel_telegram import TelegramChannel
from tai42_channel_telegram.connections import CONNECTOR_ID

_MODULES = ("register", "inbound", "signup", "connection_steps", "manager_bot", "webhook_setup")


@pytest.fixture
def register(stub_app, monkeypatch: pytest.MonkeyPatch):
    """Import the register module anew, so its import side-effects fire on emptied registries."""

    def load() -> None:
        stub_app.channels.registered.clear()
        stub_app.channels.declared_doors.clear()
        stub_app.http.routes.clear()
        stub_app.connectors.steps.clear()
        stub_app.lifecycle.startup_hooks.clear()
        stub_app.lifecycle.post_swap_hooks.clear()
        for name in _MODULES:
            monkeypatch.delitem(sys.modules, f"tai42_channel_telegram.{name}", raising=False)
        importlib.import_module("tai42_channel_telegram.register")

    return load


def _assert_registered_once(stub_app) -> None:
    assert list(stub_app.channels.registered) == ["telegram"]
    assert isinstance(stub_app.channels.registered["telegram"], TelegramChannel)
    assert [(route.path, route.methods, route.door) for route in stub_app.http.routes] == [
        ("/inbound/{bot_id}", ["POST"], "channel:telegram"),
        ("/signup", ["GET"], "channel:telegram"),
        ("/signup/status/{ticket}", ["GET"], "channel:telegram"),
        ("/manager", ["POST"], "channel:telegram"),
    ]
    assert list(stub_app.connectors.steps) == [CONNECTOR_ID]
    assert len(stub_app.lifecycle.startup_hooks) == 1
    assert len(stub_app.lifecycle.post_swap_hooks) == 1


def test_import_registers_the_channel_its_routes_steps_and_hooks(stub_app, register):
    register()
    _assert_registered_once(stub_app)
    steps = stub_app.connectors.steps[CONNECTOR_ID]
    assert None not in (steps.verify, steps.exchange, steps.after_connect, steps.revoke)
    assert steps.check_connection_settings is not None
    assert steps.connection_settings is not None
    assert list(steps.connection_settings.model_fields) == ["option_tap_ttl_seconds", "media"]


def test_the_registered_channel_names_its_connector(stub_app, register):
    register()
    assert stub_app.channels.registered["telegram"].connector_id == CONNECTOR_ID


def test_reimport_fires_registration_again(stub_app, register):
    # A live reload re-imports the modules and must fire every registration on the fresh registries.
    register()
    register()
    _assert_registered_once(stub_app)


def test_every_route_module_declares_the_channels_door(stub_app, register):
    register()
    assert stub_app.channels.declared_doors == [
        ("telegram", "tai42_channel_telegram.inbound"),
        ("telegram", "tai42_channel_telegram.signup"),
    ]


def test_duplicate_registration_raises(register, monkeypatch: pytest.MonkeyPatch):
    register()
    monkeypatch.delitem(sys.modules, "tai42_channel_telegram.register")
    with pytest.raises(ValueError, match="'telegram' is already registered"):
        importlib.import_module("tai42_channel_telegram.register")


def test_package_import_alone_does_not_register():
    # `import tai42_channel_telegram` (library use) must not touch the app handle;
    # only the register module carries the side-effect. Checked in a clean
    # subprocess (no stub app bound, no CHANNEL_TELEGRAM_* env) so the
    # in-process module cache cannot mask it.
    code = "import sys; import tai42_channel_telegram; assert 'tai42_channel_telegram.register' not in sys.modules"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHANNEL_TELEGRAM_")}
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


async def test_a_bots_webhook_follows_a_remapped_route_base(
    stub_app, register, connectors, http_recorder, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(stub_app.http, "mount_base_value", "/api/channels/tg-remap")
    register()
    setup = sys.modules["tai42_channel_telegram.webhook_setup"]
    await setup.set_webhook("1:t", "/inbound/1", ["message"], context="bot 1")
    assert '"https://example.test/api/channels/tg-remap/inbound/1"' in http_recorder.requests[0].content.decode()


async def test_startup_needs_the_webhook_secret_and_calls_no_vendor(
    stub_app, register, http_recorder, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(stub_app.http, "public_base_url_value", None)
    for name in ("DEFAULT_CONNECTION", "DEFAULT_RECIPIENT", "ALLOWED_RECIPIENTS"):
        monkeypatch.delenv(f"CHANNEL_TELEGRAM_{name}")
    reset_all_settings()
    register()
    await stub_app.lifecycle.startup_hooks[0]()
    assert http_recorder.requests == []


@pytest.mark.parametrize("secret", [None, ""], ids=["unset", "empty"])
async def test_startup_aborts_without_the_webhook_secret(
    stub_app, register, monkeypatch: pytest.MonkeyPatch, secret: str | None
):
    if secret is None:
        monkeypatch.delenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET", secret)
    reset_all_settings()
    register()
    with pytest.raises(NotConfiguredError, match="CHANNEL_TELEGRAM_WEBHOOK_SECRET"):
        await stub_app.lifecycle.startup_hooks[0]()


async def test_the_probe_starts_with_the_generation_that_serves(
    stub_app, register, fake_redis, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(stub_app.lifecycle, "periodic_loops", [])
    register()
    await stub_app.lifecycle.post_swap_hooks[0]()
    (cancel,) = stub_app.lifecycle.periodic_loops
    await cancel()
