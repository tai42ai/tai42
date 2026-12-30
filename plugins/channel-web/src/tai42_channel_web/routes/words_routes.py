"""The per-identity words management doors (authed, platform api key): read, replace and clear a web route's words.

Like the entry-gate doors they require the platform api key (declared ``public: false``) and
declare an explicit ``read``/``write`` action-class. A ``PUT`` carries the whole words object and
replaces what is stored; a body outside :class:`~tai42_channel_web.words.WebWords` answers 422 with
the model's message. Importing this module also arms the backup sections.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response
from tai42_contract.app import tai42_app
from tai42_kit.doors import register_door

# Arms the backup sections' on_startup hook. Homed in a manifest-loaded routes module the
# host imports only post-bind, never in the package ``__init__``: a pre-bind package import must
# never touch the bound handle.
from tai42_channel_web import backup as _backup  # noqa: F401
from tai42_channel_web.routes.dtos import WordsClearedResponse
from tai42_channel_web.routes.plugin_door import PLUGIN_DOOR
from tai42_channel_web.routes.record_doors import clear_record, read_record, replace_record
from tai42_channel_web.store.words import clear_words, get_words, set_words
from tai42_channel_web.words import WebWords, stored_payload

register_door(PLUGIN_DOOR)

_NO_WORDS = "no words are set for this web route"


@tai42_app.http.custom_route(
    "/words/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["GET"],
    summary="Read a web route's own words",
    tags=["channels"],
    response_model=WebWords,
    action="read",
)
async def web_words_read(request: Request) -> Response:
    """The words stored for a web route; 404 when none are set."""
    return await read_record(request, get_words, stored_payload, _NO_WORDS)


@tai42_app.http.custom_route(
    "/words/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["PUT"],
    summary="Replace a web route's own words",
    tags=["channels"],
    response_model=WebWords,
    request_model=WebWords,
    action="write",
)
async def web_words_replace(request: Request) -> Response:
    """Store the body as the route's whole words object and answer what is now stored."""
    return await replace_record(request, WebWords, set_words, stored_payload)


@tai42_app.http.custom_route(
    "/words/{identity}",
    door=PLUGIN_DOOR.name,
    methods=["DELETE"],
    summary="Clear a web route's own words",
    tags=["channels"],
    response_model=WordsClearedResponse,
    action="write",
)
async def web_words_clear(request: Request) -> Response:
    """Delete the route's words, so every page and sentence draws the built-in English; 404 when none are set."""
    return await clear_record(request, clear_words, _NO_WORDS)


# A chat's name may hold a ``/``: it travels as ``%2F`` in its one segment.
tai42_app.http.use_raw_path_key(f"{tai42_app.http.mount_base()}/words")
