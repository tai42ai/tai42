"""Registration: importing the register module registers the channel, its routes, its connector's steps and its probe;
importing the bare package registers nothing (library-safe)."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys

import pytest
from pydantic import ValidationError
from tai42_contract.channels import Channel
from tai42_kit.plugins.testing import RecordingLifecycle

import tai42_channel_twilio
from tai42_channel_twilio import TwilioChannel
from tai42_channel_twilio.connection import TwilioConnectionOwn
from tai42_channel_twilio.connection_steps import TWILIO_CONNECTION_STEPS
from tai42_channel_twilio.probe import start_probe


def _import_register_module(stub_app) -> None:
    """(Re-)import the register module and its route module so their side-effects fire freshly."""
    sys.modules.pop("tai42_channel_twilio.register", None)
    sys.modules.pop("tai42_channel_twilio.inbound", None)
    stub_app.channels.registered.clear()
    stub_app.channels.declared_doors.clear()
    stub_app.http.routes.clear()
    importlib.import_module("tai42_channel_twilio.register")


def test_importing_register_registers_channel_and_route(stub_app):
    _import_register_module(stub_app)

    assert list(stub_app.channels.registered) == ["twilio"]
    assert isinstance(stub_app.channels.registered["twilio"], TwilioChannel)
    paths = {route.path for route in stub_app.http.routes}
    assert paths == {"/inbound", "/status/{identity}"}
    assert len(stub_app.http.routes) == 2
    assert all(route.methods == ["POST"] and route.authed is None for route in stub_app.http.routes)


def test_both_routes_register_under_the_channel_door(stub_app):
    _import_register_module(stub_app)

    # The inbound messages and the delivery-status callback are both called by Twilio itself.
    assert {route.path: route.door for route in stub_app.http.routes} == {
        "/inbound": "channel:twilio",
        "/status/{identity}": "channel:twilio",
    }
    assert stub_app.channels.declared_doors == [("twilio", "tai42_channel_twilio.inbound")]


def test_the_connectors_steps_and_the_probe_register(stub_app, connectors, monkeypatch):
    monkeypatch.setattr(stub_app, "lifecycle", RecordingLifecycle())

    _import_register_module(stub_app)

    assert connectors.steps == {TwilioChannel.connector_id: TWILIO_CONNECTION_STEPS}
    assert stub_app.lifecycle.post_swap_hooks == [start_probe]


def test_bare_package_import_does_not_register():
    # `import tai42_channel_twilio` (library use) must not touch the app handle;
    # only the register module carries the side-effect. Checked in a clean
    # subprocess (no stub app bound, no CHANNEL_TWILIO_* env) so the in-process
    # module cache cannot mask it.
    code = "import sys; import tai42_channel_twilio; assert 'tai42_channel_twilio.register' not in sys.modules"
    env = {key: value for key, value in os.environ.items() if not key.startswith("CHANNEL_TWILIO_")}
    subprocess.run([sys.executable, "-c", code], check=True, env=env)


def test_twilio_channel_satisfies_the_channel_protocol():
    assert isinstance(TwilioChannel(mount_base="/api/channels/twilio"), Channel)


def test_package_exports():
    assert tai42_channel_twilio.__all__ == ["TwilioChannel", "TwilioSettings", "twilio_settings"]
    for name in tai42_channel_twilio.__all__:
        assert getattr(tai42_channel_twilio, name) is not None


def test_the_connector_declares_the_media_a_connection_sets_for_itself():
    shape = TWILIO_CONNECTION_STEPS.connection_settings
    check = TWILIO_CONNECTION_STEPS.check_connection_settings
    assert shape is TwilioConnectionOwn
    assert check is not None

    assert set(shape.model_fields) == {"media"}
    check(shape.model_validate({"media": {"max_image_bytes": 5, "image_mime_allowlist": ["image/png"]}}))
    check(shape.model_validate({"media": {"document_mime_allowlist": ["application/pdf"]}}))
    check(shape())
    with pytest.raises(ValidationError, match="extra_forbidden"):
        shape.model_validate({"max_image_bytes": 5})


def test_media_settings_that_break_a_rule_with_the_installations_are_refused_in_its_words():
    check = TWILIO_CONNECTION_STEPS.check_connection_settings
    assert check is not None

    with pytest.raises(ValueError, match="must be on the document allowlist"):
        check(TwilioConnectionOwn.model_validate({"media": {"document_none_sniff_mime_allowlist": ["text/markdown"]}}))
