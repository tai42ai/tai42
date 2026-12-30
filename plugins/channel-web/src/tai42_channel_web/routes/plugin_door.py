"""The web channel plugin's door: the routes a platform caller calls, held once for every module that registers one."""

from __future__ import annotations

from tai42_contract.doors import DoorDeclaration

#: The plugin's own caller door: the routes that manage a web route's gate, words and settings.
PLUGIN_DOOR = DoorDeclaration(
    name="plugin:tai42/channel-web",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page=None,
    owner="tai42/channel-web",
)
