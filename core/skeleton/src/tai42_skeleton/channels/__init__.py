"""Channel-delivery surface: the channel registry behind ``app.channels``.

A channel is a registered deliverer that pushes an interaction question to a
human on a specific medium and claims the reply as the question's
answer; the ``ask`` helper resolves a named channel
from the registry here at ask time. The package also hosts the ``notify_user``
helper (``notify.py``): one fire-and-forget message to a human on a named
channel, no reply expected.
"""

from __future__ import annotations

from tai42_skeleton.channels.registry import ChannelRegistry

__all__ = ["ChannelRegistry"]
