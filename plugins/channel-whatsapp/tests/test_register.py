"""Registration: importing the register module fires the channel + route side-effects;
importing the bare package registers nothing (library-safe)."""

from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys

import httpx
import tai42_kit.doors
from tai42_contract.channels import Channel
from tai42_contract.doors import DoorDeclaration

import tai42_channel_whatsapp
from tai42_channel_whatsapp import WhatsAppChannel, deployment
from tai42_channel_whatsapp.connection_steps import CONNECTION_STEPS
from tai42_channel_whatsapp.probe import start_probe

from .conftest import MOUNT_BASE, PUBLIC_URL


def _import_register_module(stub_app) -> None:
    """(Re-)import the register module and every route module so their side-effects fire freshly."""
    sys.modules.pop("tai42_channel_whatsapp.register", None)
    sys.modules.pop("tai42_channel_whatsapp.signup_page", None)
    # ``inbound`` is a package: evict it AND every submodule so re-importing it re-runs
    # the route-registration side-effect (importing the package alone would find the
    # cached ``webhook`` submodule and skip the @custom_route decorator).
    for name in [
        key
        for key in sys.modules
        if key == "tai42_channel_whatsapp.inbound" or key.startswith("tai42_channel_whatsapp.inbound.")
    ]:
        sys.modules.pop(name, None)
    stub_app.channels.registered.clear()
    stub_app.channels.declared_doors.clear()
    stub_app.http.routes.clear()
    stub_app.lifecycle.post_swap_hooks.clear()
    importlib.import_module("tai42_channel_whatsapp.register")


def test_importing_register_registers_channel_and_route(stub_app):
    _import_register_module(stub_app)

    assert list(stub_app.channels.registered) == ["whatsapp"]
    assert isinstance(stub_app.channels.registered["whatsapp"], WhatsAppChannel)
    routes = {route.path: route for route in stub_app.http.routes}
    # The webhook (GET verification + POST events), the reacting-form Flow data endpoint, and the
    # page a number is signed up on.
    assert set(routes) == {"/inbound", "/flow-data", "/signup"}
    assert routes["/inbound"].methods == ["GET", "POST"]
    assert routes["/flow-data"].methods == ["POST"]
    assert routes["/signup"].methods == ["GET"]
    # Every route is declared relative with no explicit ``authed`` and no class: the mount base and the
    # public flag come from ``tai-plugin.yml``, resolved by the runtime.
    for route in routes.values():
        assert route.authed is None
        assert route.action is None


def test_each_route_registers_under_the_door_of_its_caller(stub_app):
    _import_register_module(stub_app)

    # The webhook and the Flow data endpoint are called by Meta, the channel's outside party;
    # the sign-up page is opened by a browser that names nobody.
    assert {route.path: route.door for route in stub_app.http.routes} == {
        "/inbound": "channel:whatsapp",
        "/flow-data": "channel:whatsapp",
        "/signup": "plugin:tai42/channel-whatsapp:public",
    }
    assert sorted(stub_app.channels.declared_doors) == [
        ("whatsapp", "tai42_channel_whatsapp.inbound.flow_data"),
        ("whatsapp", "tai42_channel_whatsapp.inbound.webhook"),
    ]


def test_the_sign_up_page_declares_the_plugins_public_door(stub_app, monkeypatch):
    declared: list[DoorDeclaration] = []
    monkeypatch.setattr(tai42_kit.doors, "register_door", declared.append)

    _import_register_module(stub_app)

    assert declared == [
        DoorDeclaration(
            name="plugin:tai42/channel-whatsapp:public",
            identity="public",
            thread="none",
            may_start=(),
            studio_page=None,
            owner="tai42/channel-whatsapp",
        )
    ]


def test_importing_register_registers_the_connectors_steps_and_the_probe(stub_app):
    stub_app.connectors.registered_steps.clear()

    _import_register_module(stub_app)

    assert stub_app.connectors.registered_steps == {"whatsapp": CONNECTION_STEPS}
    assert stub_app.lifecycle.post_swap_hooks == [start_probe]


def test_importing_register_keeps_the_base_the_doors_are_mounted_at(stub_app, monkeypatch):
    monkeypatch.setattr(deployment, "_mount_base", None)

    _import_register_module(stub_app)

    assert deployment.door_address("/inbound") == f"{PUBLIC_URL}{MOUNT_BASE}/inbound"


def test_the_code_exchanges_query_is_masked_in_the_transports_log(stub_app, caplog):
    _import_register_module(stub_app)
    url = httpx.URL(
        "https://graph.facebook.com/v23.0/oauth/access_token",
        params={"client_id": "app-1", "client_secret": "the-app-secret", "code": "the-code"},
    )

    with caplog.at_level(logging.INFO, logger="httpx"):
        # The record httpx writes for a request it made.
        logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "GET", url, "HTTP/1.1", 200, "OK")

    assert "/oauth/access_token" in caplog.text
    assert "the-app-secret" not in caplog.text
    assert "the-code" not in caplog.text


def test_bare_package_import_does_not_register():
    # `import tai42_channel_whatsapp` (library use) must not touch the app
    # handle; only the register module carries the side-effect. Checked in a clean
    # subprocess (no stub app bound, no CHANNEL_WHATSAPP_* env) so the
    # in-process module cache cannot mask it.
    code = "import sys; import tai42_channel_whatsapp; assert 'tai42_channel_whatsapp.register' not in sys.modules"
    env = {key: value for key, value in os.environ.items() if not key.startswith("CHANNEL_WHATSAPP_")}
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


def test_channel_satisfies_the_channel_protocol():
    assert isinstance(WhatsAppChannel(), Channel)


def test_package_exports():
    assert tai42_channel_whatsapp.__all__ == [
        "WhatsAppChannel",
        "WhatsAppSettings",
        "whatsapp_settings",
    ]
    for name in tai42_channel_whatsapp.__all__:
        assert getattr(tai42_channel_whatsapp, name) is not None
