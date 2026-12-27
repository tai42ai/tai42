"""Registration side-effects: the ``"web"`` channel and its public chat routes.

Loaded when the manifest's ``channel_modules`` lists ``tai42_channel_web.register``.
Importing THIS module registers the channel on ``tai42_app.channels`` and (via the
``routes`` import) the public ``/api/channels/web`` routes — the chat page, its
assets, and the message/stream/answer/rotate routes; importing the package
``__init__`` alone does NOT (library use).
"""

from tai42_contract.app import tai42_app

import tai42_channel_web.routes  # noqa: F401  (route registration side-effect)
from tai42_channel_web.channel import WebChannel
from tai42_channel_web.channel_door import CHANNEL_NAME

tai42_app.channels.register(CHANNEL_NAME, WebChannel())
