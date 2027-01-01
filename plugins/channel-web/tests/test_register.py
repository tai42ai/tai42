"""Registration: importing the register module fires the channel + route side-effects;
importing the bare package registers nothing (library-safe)."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import tai42_kit.doors
import yaml
from tai42_contract.channels import Channel
from tai42_contract.doors import DoorDeclaration
from tai42_contract.plugins import PluginSpec

import tai42_channel_web
from tai42_channel_web import WebChannel
from tai42_channel_web.published_chat import PublishedChat

from .conftest import MOUNT_BASE

_ROUTE_MODULES = (
    "tai42_channel_web.register",
    "tai42_channel_web.routes",
    "tai42_channel_web.routes.page_routes",
    "tai42_channel_web.routes.message_routes",
    "tai42_channel_web.routes.upload_routes",
    "tai42_channel_web.routes.stream_routes",
    "tai42_channel_web.routes.answer_routes",
    "tai42_channel_web.routes.reaction_routes",
    "tai42_channel_web.routes.session_routes",
    "tai42_channel_web.routes.gate_routes",
    "tai42_channel_web.routes.settings_routes",
)
_ROOT_SPEC = Path(__file__).resolve().parent.parent / "tai-plugin.yml"


@contextmanager
def _freshly_registered(stub_app) -> Iterator[list]:
    """Re-import ``register`` (and, via it, every routes module) so the side effects fire
    afresh, yielding the routes registered on the stub. The module objects and the shared
    stub-app registrations are snapshotted and restored, so a re-imported ``routes`` module
    never leaks a second, non-identical copy of its handler classes into a later test."""
    saved_modules = {name: sys.modules.get(name) for name in _ROUTE_MODULES}
    saved_channels = dict(stub_app.channels.registered)
    saved_declared_doors = list(stub_app.channels.declared_doors)
    saved_routes = list(stub_app.http.routes)
    saved_page_kinds = list(stub_app.page_kinds.registered)
    for name in saved_modules:
        sys.modules.pop(name, None)
    stub_app.channels.registered.clear()
    stub_app.channels.declared_doors.clear()
    stub_app.http.routes.clear()
    stub_app.page_kinds.registered.clear()
    try:
        importlib.import_module("tai42_channel_web.register")
        yield list(stub_app.http.routes)
    finally:
        for name, module in saved_modules.items():
            if module is not None:
                sys.modules[name] = module
        stub_app.channels.registered.clear()
        stub_app.channels.registered.update(saved_channels)
        stub_app.channels.declared_doors[:] = saved_declared_doors
        stub_app.http.routes[:] = saved_routes
        stub_app.page_kinds.registered[:] = saved_page_kinds


def test_importing_register_registers_channel_and_routes(stub_app):
    with _freshly_registered(stub_app) as routes:
        assert list(stub_app.channels.registered) == ["web"]
        assert isinstance(stub_app.channels.registered["web"], WebChannel)
        # Routes are declared RELATIVE to the item's mount base; the runtime resolves
        # them to absolute paths and the public flag from ``tai-plugin.yml``, so the
        # module passes no explicit ``authed``.
        paths = {route.path for route in routes}
        assert paths == {
            "/chat/{identity}",
            "/assets/{file}",
            "/messages",
            "/messages/{message_id}/reaction",
            "/uploads/{identity}",
            "/stream",
            "/questions/{interaction_id}/answer",
            "/questions/{interaction_id}/react",
            "/forms/{token}",
            "/session/rotate",
            "/gates/{identity}",
            "/gates/{identity}/codes",
            "/gates/{identity}/codes/{code_id}",
            "/settings/{identity}",
        }
        # The module defers auth to the declaration for every door (no explicit
        # ``authed``). The chat doors pass no action; the entry-gate and settings management
        # doors each declare an explicit action-class (an authed door with none refuses to
        # register).
        assert all(route.authed is None for route in routes)
        public = {route.path for route in routes if route.action is None}
        managed = {(route.path, tuple(route.methods), route.action) for route in routes if route.action is not None}
        assert public == {
            "/chat/{identity}",
            "/assets/{file}",
            "/messages",
            "/messages/{message_id}/reaction",
            "/uploads/{identity}",
            "/stream",
            "/questions/{interaction_id}/answer",
            "/questions/{interaction_id}/react",
            "/forms/{token}",
            "/session/rotate",
        }
        assert managed == {
            ("/gates/{identity}", ("GET",), "read"),
            ("/gates/{identity}", ("PUT",), "write"),
            ("/gates/{identity}/codes", ("POST",), "write"),
            ("/gates/{identity}/codes/{code_id}", ("DELETE",), "write"),
            ("/settings/{identity}", ("GET",), "read"),
            ("/settings/{identity}", ("PUT",), "write"),
            ("/settings/{identity}", ("DELETE",), "write"),
        }


def test_importing_register_registers_the_chat_page_kind_at_the_channels_mount(stub_app):
    with _freshly_registered(stub_app):
        (kind,) = stub_app.page_kinds.registered
    assert isinstance(kind, PublishedChat)
    assert kind.page_path("assistant") == f"{MOUNT_BASE}/chat/assistant"


def test_each_route_registers_under_the_door_of_its_caller(stub_app):
    # The visitor's chat routes are entered by the channel's outside party; the entry-gate
    # and settings management routes by a platform caller.
    with _freshly_registered(stub_app) as routes:
        doors = {(route.path, method): route.door for route in routes for method in route.methods}
    visitor = {
        ("/chat/{identity}", "GET"),
        ("/assets/{file}", "GET"),
        ("/messages", "POST"),
        ("/messages/{message_id}/reaction", "POST"),
        ("/uploads/{identity}", "POST"),
        ("/stream", "GET"),
        ("/questions/{interaction_id}/answer", "POST"),
        ("/questions/{interaction_id}/react", "POST"),
        ("/forms/{token}", "POST"),
        ("/session/rotate", "POST"),
    }
    managed = {
        ("/gates/{identity}", "GET"),
        ("/gates/{identity}", "PUT"),
        ("/gates/{identity}/codes", "POST"),
        ("/gates/{identity}/codes/{code_id}", "DELETE"),
        ("/settings/{identity}", "GET"),
        ("/settings/{identity}", "PUT"),
        ("/settings/{identity}", "DELETE"),
    }
    assert doors == dict.fromkeys(visitor, "channel:web") | dict.fromkeys(managed, "plugin:tai42/channel-web")


def test_every_visitor_route_module_declares_the_channel_door(stub_app):
    with _freshly_registered(stub_app):
        declared = sorted(stub_app.channels.declared_doors)
    assert declared == [
        ("web", "tai42_channel_web.routes.answer_routes"),
        ("web", "tai42_channel_web.routes.message_routes"),
        ("web", "tai42_channel_web.routes.page_routes"),
        ("web", "tai42_channel_web.routes.reaction_routes"),
        ("web", "tai42_channel_web.routes.session_routes"),
        ("web", "tai42_channel_web.routes.stream_routes"),
        ("web", "tai42_channel_web.routes.upload_routes"),
    ]


@pytest.mark.parametrize(
    "module",
    [
        "tai42_channel_web.routes.gate_routes",
        "tai42_channel_web.routes.settings_routes",
    ],
)
def test_each_management_route_module_declares_the_plugin_door(stub_app, monkeypatch, module):
    declared: list[DoorDeclaration] = []
    monkeypatch.setattr(tai42_kit.doors, "register_door", declared.append)
    monkeypatch.setattr(stub_app.http, "routes", [])
    parent, _, child = module.rpartition(".")
    monkeypatch.setattr(sys.modules[parent], child, sys.modules[module])
    monkeypatch.delitem(sys.modules, module)

    importlib.import_module(module)

    assert declared == [
        DoorDeclaration(
            name="plugin:tai42/channel-web",
            identity="caller",
            thread="none",
            may_start=(),
            studio_page=None,
            owner="tai42/channel-web",
        )
    ]


def test_the_registered_channel_declares_an_identity_hint(stub_app):
    with _freshly_registered(stub_app):
        hint = getattr(stub_app.channels.registered["web"], "identity_hint", None)
    assert isinstance(hint, str)
    assert hint.strip()


def test_registered_routes_match_the_plugin_spec_declarations(stub_app):
    # The runtime refuses to mount a route the item's ``tai-plugin.yml`` block does not
    # declare and resolves each route's auth from the declared ``public`` flag alone, so
    # the registered rows and the declared rows must agree exactly, public flag included
    # (a public route passes no action-class; an authed route declares one).
    spec = PluginSpec.model_validate(yaml.safe_load(_ROOT_SPEC.read_text(encoding="utf-8")))
    item = next(item for item in spec.provides if item.name == "web")
    assert item.routes is not None
    declared = {(row.path, method, row.public) for row in item.routes.paths for method in row.methods}
    with _freshly_registered(stub_app) as routes:
        registered = {
            (route.path, method.upper(), route.action is None) for route in routes for method in route.methods
        }
    assert registered == declared


def test_bare_package_import_does_not_register():
    # `import tai42_channel_web` (library use) must not touch the app handle; only
    # the register module carries the side-effect. Checked in a clean subprocess (no
    # stub app bound, no CHANNEL_WEB_* env) so the module cache cannot mask it.
    code = "import sys; import tai42_channel_web; assert 'tai42_channel_web.register' not in sys.modules"
    env = {key: value for key, value in os.environ.items() if not key.startswith("CHANNEL_WEB_")}
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


def test_channel_satisfies_the_channel_protocol():
    assert isinstance(WebChannel(), Channel)


def test_channel_advertises_media_and_interactive_but_not_template():
    channel = WebChannel()
    assert getattr(channel, "supports_media_notifications", False) is True
    assert getattr(channel, "supports_interactive_notifications", False) is True
    # A template is a vendor construct; the web channel advertises none.
    assert getattr(channel, "supports_template_notifications", False) is False


def test_package_exports():
    assert tai42_channel_web.__all__ == ["WebChannel", "WebSettings", "web_settings"]
    for name in tai42_channel_web.__all__:
        assert getattr(tai42_channel_web, name) is not None
