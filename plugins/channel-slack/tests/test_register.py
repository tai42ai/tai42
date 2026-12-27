"""Registration: importing the register module registers the channel and the
inbound route; a bare package import registers nothing (library-safe split)."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys

import pytest
from tai42_contract.channels import Channel
from tai42_kit.settings import NotConfiguredError

import tai42_channel_slack
from tai42_channel_slack import SlackChannel, inbound


@pytest.fixture(autouse=True)
def _modules_as_imported(monkeypatch) -> None:
    """The package's modules stand again after each test, so a patch by path reaches the copy other tests hold."""
    monkeypatch.setattr(tai42_channel_slack, "inbound", inbound)
    for name, module in list(sys.modules.items()):
        if name.startswith("tai42_channel_slack."):
            monkeypatch.setitem(sys.modules, name, module)


def _import_register_module(stub_app) -> None:
    """(Re-)import the register module so its side-effects fire freshly."""
    stub_app.channels.registered.clear()
    stub_app.channels.declared_doors.clear()
    stub_app.http.routes.clear()
    stub_app.lifecycle.startup_hooks.clear()
    sys.modules.pop("tai42_channel_slack.register", None)
    # ``inbound`` is a package; evict it AND every submodule so the door modules
    # re-execute their ``@custom_route`` decorators and the routes re-register.
    prefix = "tai42_channel_slack.inbound"
    for name in [n for n in sys.modules if n == prefix or n.startswith(prefix + ".")]:
        sys.modules.pop(name, None)
    importlib.import_module("tai42_channel_slack.register")


def test_import_registers_channel_and_inbound_route(stub_app):
    _import_register_module(stub_app)

    assert isinstance(stub_app.channels.registered["slack"], SlackChannel)
    route = stub_app.http.routes["/inbound"]
    assert route.methods == ["POST"]
    assert route.authed is None
    assert route.summary
    assert route.tags == ["channels"]


def test_the_registered_channel_declares_an_identity_hint(stub_app):
    _import_register_module(stub_app)

    hint = getattr(stub_app.channels.registered["slack"], "identity_hint", None)
    assert isinstance(hint, str)
    assert hint.strip()


def test_import_registers_the_interactivity_route(stub_app):
    _import_register_module(stub_app)

    route = stub_app.http.routes["/interactive"]
    assert route.methods == ["POST"]
    assert route.authed is None
    assert route.summary
    assert route.tags == ["channels"]


def test_every_route_registers_under_the_channel_door(stub_app):
    _import_register_module(stub_app)

    # Both routes are called by Slack itself, the channel's outside party.
    assert {path: route.door for path, route in stub_app.http.routes.items()} == {
        "/inbound": "channel:slack",
        "/interactive": "channel:slack",
    }


def test_every_route_module_declares_the_channel_door(stub_app):
    _import_register_module(stub_app)

    assert sorted(stub_app.channels.declared_doors) == [
        ("slack", "tai42_channel_slack.inbound.events"),
        ("slack", "tai42_channel_slack.inbound.interactive"),
    ]


def test_import_registers_the_bot_user_id_boot_guard(stub_app):
    _import_register_module(stub_app)

    # Exactly one startup hook: the bot_user_id config guard (no webhook to set).
    assert len(stub_app.lifecycle.startup_hooks) == 1


async def test_boot_guard_raises_when_bot_user_id_unset(stub_app, no_slack_env):
    _import_register_module(stub_app)

    with pytest.raises(NotConfiguredError, match="CHANNEL_SLACK_BOT_USER_ID"):
        await stub_app.lifecycle.startup_hooks[0]()


async def test_boot_guard_passes_when_bot_user_id_set(stub_app, slack_env):
    _import_register_module(stub_app)

    # A fully configured channel boots clean — the guard returns without raising.
    await stub_app.lifecycle.startup_hooks[0]()


def test_slack_channel_advertises_form_delivery():
    assert SlackChannel.supports_form_delivery is True


def test_slack_channel_advertises_form_reaction():
    # A reacting form routes its triggers back through the interactivity door, so the channel
    # advertises the capability and the ask door never refuses a reacting form to it.
    assert SlackChannel.supports_form_reaction is True


def test_duplicate_registration_raises(stub_app):
    _import_register_module(stub_app)

    # Re-import WITHOUT clearing the captures: the second module-level
    # register call must raise through the registry's duplicate guard.
    sys.modules.pop("tai42_channel_slack.register", None)
    with pytest.raises(ValueError, match="already registered"):
        importlib.import_module("tai42_channel_slack.register")


def test_bare_package_import_does_not_register():
    # `import tai42_channel_slack` (library use) must not touch the app handle or
    # demand any CHANNEL_SLACK_* env; only the register module carries the
    # side-effect. Checked in a clean subprocess (no stub app bound, no env)
    # so the in-process module cache cannot mask it.
    code = "import sys; import tai42_channel_slack; assert 'tai42_channel_slack.register' not in sys.modules"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CHANNEL_SLACK_")}
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


def test_slack_channel_satisfies_the_contract_protocol():
    assert isinstance(SlackChannel(), Channel)
