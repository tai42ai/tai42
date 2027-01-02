"""The media formats' doors under ``/api/media-formats``: the formats, the conversions and the places.

The writes of the list for everyone are ``fenced``, an administrator's. Every other door is open to
whoever is signed in: a write changes the caller's own, and the save of a place's lines asks for the
right on that place itself.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.media_formats import PlaceConversionsBody
from tai42_kit.doors import register_door

from tai42_skeleton.operations.adapter import read_json_object, register_operation_route, validate_body
from tai42_skeleton.operations.decorator import operation_metadata_of
from tai42_skeleton.operations.errors import ValidationRejectedError
from tai42_skeleton.operations.media_formats import declare_media_conversion as _declare_media_conversion_op
from tai42_skeleton.operations.media_formats import declare_my_media_conversion as _declare_my_media_conversion_op
from tai42_skeleton.operations.media_formats import list_conversion_places as _list_conversion_places_op
from tai42_skeleton.operations.media_formats import list_media_conversions as _list_media_conversions_op
from tai42_skeleton.operations.media_formats import list_media_formats as _list_media_formats_op
from tai42_skeleton.operations.media_formats import remove_media_conversion as _remove_media_conversion_op
from tai42_skeleton.operations.media_formats import remove_my_media_conversion as _remove_my_media_conversion_op
from tai42_skeleton.operations.media_formats import set_default_media_conversion as _set_default_media_conversion_op
from tai42_skeleton.operations.media_formats import (
    set_default_my_media_conversion as _set_default_my_media_conversion_op,
)
from tai42_skeleton.operations.media_formats import set_place_conversions as _set_place_conversions_op

#: The media formats' door.
API_MEDIA_FORMATS_DOOR = DoorDeclaration(
    name="api:media-formats",
    identity="caller",
    thread="none",
    may_start=(),
    studio_page="media-formats",
    owner=__name__,
)
register_door(API_MEDIA_FORMATS_DOOR)


async def _extract_lines(request: Request) -> dict[str, Any]:
    """The lines the body sets; refused in the words of the rule a line breaks."""
    body = await read_json_object(request)
    return dict(validate_body(PlaceConversionsBody, body, "place's conversions", error=ValidationRejectedError))


list_media_formats = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_media_formats_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats",
    method="GET",
    action="read",
    self_service=True,
)

list_media_conversions = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_media_conversions_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/conversions",
    method="GET",
    action="read",
    self_service=True,
)

declare_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_declare_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/conversions",
    method="POST",
    action="fenced",
)

set_default_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_default_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/conversions/{from_format}/{to_format}/default",
    method="PUT",
    action="fenced",
)

remove_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/conversions/{from_format}/{to_format}/{tool}",
    method="DELETE",
    action="fenced",
)

declare_my_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_declare_my_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/my-conversions",
    method="POST",
    action="write",
    self_service=True,
)

set_default_my_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_default_my_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/my-conversions/{from_format}/{to_format}/default",
    method="PUT",
    action="write",
    self_service=True,
)

remove_my_media_conversion = register_operation_route(
    tai42_app,
    operation_metadata_of(_remove_my_media_conversion_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/my-conversions/{from_format}/{to_format}/{tool}",
    method="DELETE",
    action="write",
    self_service=True,
)

list_conversion_places = register_operation_route(
    tai42_app,
    operation_metadata_of(_list_conversion_places_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/places",
    method="GET",
    action="read",
    self_service=True,
)

set_place_conversions = register_operation_route(
    tai42_app,
    operation_metadata_of(_set_place_conversions_op),
    door=API_MEDIA_FORMATS_DOOR.name,
    path="/api/media-formats/places/{kind}/{name}",
    method="PUT",
    context_extractor=_extract_lines,
    action="write",
    self_service=True,
)

# A format holds a slash: these doors match on the raw path, so an encoded ``%2F`` stays inside its one segment.
tai42_app.http.use_raw_path_key("/api/media-formats/conversions/{from_format}")
tai42_app.http.use_raw_path_key("/api/media-formats/my-conversions/{from_format}")
