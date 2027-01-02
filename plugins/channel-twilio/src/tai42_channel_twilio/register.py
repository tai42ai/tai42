"""Registration side-effects: the ``"twilio"`` channel, its connector's steps, its probe and its two webhook routes.

Loaded when the manifest's ``channel_modules`` lists ``tai42_channel_twilio.register``.
Importing THIS module registers them; importing the package ``__init__`` alone does NOT (library use).

A number's inbound webhook is configured OUT-OF-BAND (console/REST): point "A message
comes in" at ``{public base URL}/api/channels/twilio/inbound`` (HTTP POST). The plugin
never mutates Twilio account configuration.
"""

from importlib import import_module

from tai42_contract.app import tai42_app

from tai42_channel_twilio.channel import TwilioChannel
from tai42_channel_twilio.channel_door import CHANNEL_NAME, CONNECTOR_ID
from tai42_channel_twilio.connection_steps import TWILIO_CONNECTION_STEPS
from tai42_channel_twilio.probe import start_probe

# Loaded for its effect alone: it registers the two webhook routes.
import_module("tai42_channel_twilio.inbound")

tai42_app.channels.register(CHANNEL_NAME, TwilioChannel(mount_base=tai42_app.http.mount_base()))
tai42_app.connectors.register_connection_steps(CONNECTOR_ID, TWILIO_CONNECTION_STEPS)
tai42_app.lifecycle.on_post_swap(start_probe)
