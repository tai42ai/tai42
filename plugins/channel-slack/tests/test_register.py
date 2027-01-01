"""Registration: importing the register module registers the channel and the
inbound route; a bare package import registers nothing (library-safe split)."""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError
from tai42_contract.channels import Channel

import tai42_channel_slack
from tai42_channel_slack import SlackChannel, inbound
from tai42_channel_slack.connection import SlackConnectionOwn
from tai42_channel_slack.connection_steps import CONNECTION_STEPS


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
    stub_app.lifecycle.post_swap_hooks.clear()
    stub_app.connectors.steps.clear()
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


def test_the_registered_channel_names_its_connector(stub_app):
    _import_register_module(stub_app)

    assert stub_app.channels.registered["slack"].connector_id == "slack_bot"


def test_import_registers_the_connectors_steps(stub_app):
    _import_register_module(stub_app)

    steps = stub_app.connectors.steps["slack_bot"]
    assert steps.verify is not None
    assert steps.revoke is not None
    # A pasted token has no page to come back from, and the app's event URL is set once at Slack.
    assert steps.exchange is None
    assert steps.after_connect is None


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


def test_the_channel_boots_with_no_setting_of_its_own(stub_app, no_slack_env):
    _import_register_module(stub_app)

    assert stub_app.lifecycle.startup_hooks == []


async def test_the_serving_generation_starts_the_probe_and_is_handed_its_cancel(stub_app, slack_env):
    _import_register_module(stub_app)
    stub_app.lifecycle.periodic_loops.clear()

    (start,) = stub_app.lifecycle.post_swap_hooks
    await start()

    (cancel,) = stub_app.lifecycle.periodic_loops
    (task,) = [task for task in asyncio.all_tasks() if task.get_name() == "tai-channel-probe-slack_bot"]
    await cancel()
    assert task.cancelled()


def test_slack_channel_advertises_form_delivery():
    assert SlackChannel.supports_form_delivery is True


def test_slack_channel_advertises_form_reaction():
    # A reacting form routes its triggers back through the interactivity door, so the channel
    # advertises the capability and the ask door never refuses a reacting form to it.
    assert SlackChannel.supports_form_reaction is True


def test_slack_channel_advertises_message_reactions():
    assert SlackChannel.supports_message_reactions is True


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


def test_the_connector_declares_the_media_a_connection_sets_for_itself():
    shape = CONNECTION_STEPS.connection_settings
    check = CONNECTION_STEPS.check_connection_settings
    assert shape is SlackConnectionOwn
    assert check is not None

    assert set(shape.model_fields) == {"media"}
    check(shape.model_validate({"media": {"max_image_bytes": 5, "image_mime_allowlist": ["image/png"]}}))
    check(shape.model_validate({"media": {"document_mime_allowlist": ["application/pdf"]}}))
    check(shape())
    with pytest.raises(ValidationError, match="extra_forbidden"):
        shape.model_validate({"max_image_bytes": 5})


def test_media_settings_that_break_a_rule_with_the_installations_are_refused_in_its_words():
    check = CONNECTION_STEPS.check_connection_settings
    assert check is not None

    with pytest.raises(ValueError, match="must be on the document allowlist"):
        check(SlackConnectionOwn.model_validate({"media": {"document_none_sniff_mime_allowlist": ["text/markdown"]}}))
