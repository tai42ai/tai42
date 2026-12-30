"""Slack channel plugin.

Delivers ``ask`` questions to a Slack channel and takes their answers from
thread replies, button taps and forms. Importing this
package does NOT register anything (library use); the runtime imports
:mod:`tai42_channel_slack.register` to register the ``"slack"`` channel and its
inbound route.
"""

from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.settings import SlackSettings, slack_settings

__all__ = ["SlackChannel", "SlackSettings", "slack_settings"]
