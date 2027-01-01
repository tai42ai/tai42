"""Registration side-effects: the ``"web"`` channel, its public chat routes and the page kind ``chat``.

Loaded when the manifest's ``channel_modules`` lists ``tai42_channel_web.register``.
Importing THIS module registers the channel on ``tai42_app.channels``, the page kind on
``tai42_app.page_kinds`` and (via the ``routes`` import) the public ``/api/channels/web``
routes — the chat page, its assets, and the message/stream/answer/rotate routes; importing
the package ``__init__`` alone does NOT (library use).
"""

from importlib import import_module

from tai42_contract.app import tai42_app

from tai42_channel_web.channel import WebChannel
from tai42_channel_web.channel_door import CHANNEL_NAME
from tai42_channel_web.published_chat import PublishedChat

# Loaded for its effect alone: it registers the channel's routes.
import_module("tai42_channel_web.routes")

tai42_app.channels.register(CHANNEL_NAME, WebChannel())
tai42_app.page_kinds.register(PublishedChat(tai42_app.http.mount_base()))
