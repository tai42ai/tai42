"""The per-identity settings management doors (authed, platform api key): read, replace and clear a chat's own settings.

They require the platform api key (declared ``public: false``) and declare an explicit
``read``/``write`` action-class. A ``PUT`` carries the whole settings object and replaces what is
stored; a body outside :class:`~tai42_channel_web.store.chat_settings.WebChatSettings` answers 422
with the model's message, and one whose media lists break a rule of the media settings beside the
installation's with that rule's. Importing this module also arms the backup sections.
"""

from __future__ import annotations

from importlib import import_module

from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door
from tai42_kit.interactions import media_ingest_own_checked

from tai42_channel_web.routes.dtos import SettingsClearedResponse
from tai42_channel_web.routes.plugin_door import PLUGIN_DOOR
from tai42_channel_web.routes.record_doors import clear_record, read_record, replace_record
from tai42_channel_web.store.chat_settings import (
    WebChatSettings,
    clear_chat_settings,
    get_chat_settings,
    set_chat_settings,
    settings_payload,
)

# Loaded for its effect alone: it arms the backup sections' startup hook. It touches the bound handle,
# so it is loaded by a routes module, which the host imports only once bound, never by the package.
import_module("tai42_channel_web.backup")

register_door(PLUGIN_DOOR)

_NO_SETTINGS = "no settings are set for this web route"


@tai42_app.http.custom_route(
    "/settings/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["GET"],
    summary="Read a web route's own settings",
    tags=["channels"],
    response_model=WebChatSettings,
    action="read",
)
async def web_settings_read(request: Request) -> Response:
    """The settings stored for a web route, its set members alone; 404 when none are set."""
    return await read_record(request, get_chat_settings, settings_payload, _NO_SETTINGS)


@tai42_app.http.custom_route(
    "/settings/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["PUT"],
    summary="Replace a web route's own settings",
    tags=["channels"],
    response_model=WebChatSettings,
    request_model=WebChatSettings,
    action="write",
)
async def web_settings_replace(request: Request) -> Response:
    """Store the body as the route's whole settings object and answer what is now stored."""
    return await replace_record(
        request,
        WebChatSettings,
        set_chat_settings,
        settings_payload,
        check=lambda settings: media_ingest_own_checked(settings.media),
    )


@tai42_app.http.custom_route(
    "/settings/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["DELETE"],
    summary="Clear a web route's own settings",
    tags=["channels"],
    response_model=SettingsClearedResponse,
    action="write",
)
async def web_settings_clear(request: Request) -> Response:
    """Delete the route's settings, so the installation's values apply; 404 when none are set."""
    return await clear_record(request, clear_chat_settings, _NO_SETTINGS)


# A chat's name may hold a ``/``: it travels as ``%2F`` in its one segment.
tai42_app.http.use_raw_path_key(f"{tai42_app.http.mount_base()}/settings")
