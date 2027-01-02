"""Registration side-effects: the channel, its connector's steps, its probe and its inbound doors.

Importing this module registers :class:`SlackChannel` under ``"slack"`` and imports
:mod:`tai42_channel_slack.inbound` so both inbound doors register too. The manifest names this module
in ``channel_modules``; importing the package ``__init__`` alone does NOT register (library use).

The app's request URLs and event subscriptions are set once at Slack by the operator, so a connection
needs no act there as it is made.
"""

from importlib import import_module

from tai42_contract.app import tai42_app

from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.channel_door import CHANNEL_NAME
from tai42_channel_slack.connection import CONNECTOR_ID
from tai42_channel_slack.connection_steps import CONNECTION_STEPS
from tai42_channel_slack.probe import start_probe

# Loaded for its effect alone: it registers both inbound doors.
import_module("tai42_channel_slack.inbound")

tai42_app.channels.register(CHANNEL_NAME, SlackChannel())
tai42_app.connectors.register_connection_steps(CONNECTOR_ID, CONNECTION_STEPS)
tai42_app.lifecycle.on_post_swap(start_probe)
