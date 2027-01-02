"""Media format operations: the formats, the two lists of conversions, and the places with their lines.

A conversion stands in the list for everyone, an administrator's to change, or in the acting principal's
own. With no skeleton database the reads of conversions answer none and their writes are refused as not
configured. The two operations over places ask for the right on the place themselves: the kind's own list
and its own save decide it, each by :func:`~tai42_skeleton.authz.check`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence

from pydantic import BaseModel, ConfigDict
from tai42_contract.errors import CompletionOwedError
from tai42_contract.media_formats import (
    ConversionLine,
    ConversionPlace,
    ConversionPlaceLine,
    MediaConversion,
    MediaConversionDeclare,
    MediaConversionRecord,
    PlaceConversionsBody,
)
from tai42_contract.ownership import OwnerEndedError, RecordOutOfReachError
from tai42_kit.db import component_store_configured

from tai42_skeleton.access_control.management import principal_display_names, shown_principal_name
from tai42_skeleton.app import instance
from tai42_skeleton.authz.check import check
from tai42_skeleton.authz.execution_identity import get_execution_identity
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.not_configured import not_configured_message
from tai42_skeleton.media_formats.fit import check_everyone_may_run, check_fit
from tai42_skeleton.media_formats.formats import offered_formats, pair_label
from tai42_skeleton.media_formats.lines import ConversionLinesRefusedError, check_lines
from tai42_skeleton.media_formats.places import (
    ConversionPlaceKind,
    ConversionPlaceRecord,
    conversion_place_kind,
    conversion_place_kinds,
)
from tai42_skeleton.media_formats.store import (
    DefaultConversions,
    declare_conversion,
    list_conversions,
    read_defaults,
    remove_conversion,
    set_default_conversion,
)
from tai42_skeleton.operations._authority import require_admin, resolve_caller
from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation, operation_metadata_of
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    NotSupportedError,
    OperationFailedError,
    PermissionDeniedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations.response_models.media_formats import (
    ConversionPlaceListView,
    MediaConversionListView,
    MediaConversionRemoved,
    MediaFormatListView,
)
from tai42_skeleton.ownership.check import acting_owns
from tai42_skeleton.ownership.standing import acting_owner
from tai42_skeleton.tools.dispatch_gate import tools_in_reach
from tai42_skeleton.tools.registered import registered_tools


class MediaConversionDefault(BaseModel):
    """The tool to make the default of a pair."""

    model_config = ConfigDict(extra="forbid")

    tool: str


# -- the conversions ---------------------------------------------------------


def _require_store() -> None:
    if not component_store_configured(SKELETON_COMPONENT):
        raise NotSupportedError(
            not_configured_message("media conversions store"), extra={"code": "media-formats-not-configured"}
        )


def _acting_principal() -> str:
    """The principal who declares, and whose own list the caller's is."""
    principal = acting_owner()
    if principal is None:
        raise OperationFailedError("no principal acts, so no list of conversions is the caller's")
    return principal


async def _as_read(conversions: Sequence[MediaConversionRecord]) -> list[MediaConversion]:
    """``conversions`` with what the deployment and the caller's reach say of their tools."""
    loaded = await registered_tools(instance.app, (conversion.tool for conversion in conversions))
    reached = await tools_in_reach(instance.app, loaded)
    return [
        MediaConversion(
            **conversion.model_dump(), loaded=conversion.tool in loaded, in_reach=conversion.tool in reached
        )
        for conversion in conversions
    ]


def _of_list(owner: str | None) -> str:
    return "for everyone" if owner is None else "in your own list"


def _not_declared(owner: str | None, from_format: str, to_format: str, tool: str) -> NotFoundError:
    return NotFoundError(f"{tool} is not declared for {pair_label(from_format, to_format)} {_of_list(owner)}")


async def _declare(owner: str | None, declared: MediaConversionDeclare) -> MediaConversion:
    declared_by = _acting_principal()
    _require_store()
    if declared.tool not in await tools_in_reach(instance.app, await registered_tools(instance.app, [declared.tool])):
        raise NotFoundError(f"unknown tool: {declared.tool}", extra={"field": "tool"})
    file_argument = await check_fit(declared, for_everyone=owner is None)
    stored = await declare_conversion(owner, declared, file_argument=file_argument, declared_by=declared_by)
    if stored is None:
        pair = pair_label(declared.from_format, declared.to_format)
        raise ConflictError(f"{declared.tool} is already declared for {pair} {_of_list(owner)}")
    return (await _as_read([stored]))[0]


async def _set_default(owner: str | None, from_format: str, to_format: str, tool: str) -> MediaConversion:
    stored = await set_default_conversion(owner, from_format, to_format, tool)
    if stored is None:
        raise _not_declared(owner, from_format, to_format, tool)
    return (await _as_read([stored]))[0]


async def _remove(owner: str | None, from_format: str, to_format: str, tool: str) -> MediaConversionRemoved:
    if not await remove_conversion(owner, from_format, to_format, tool):
        raise _not_declared(owner, from_format, to_format, tool)
    return MediaConversionRemoved(from_format=from_format, to_format=to_format, tool=tool)


def _declaration(
    from_format: str, to_format: str, tool: str, file_argument: str | None, make_default: bool
) -> MediaConversionDeclare:
    given = {
        "from_format": from_format,
        "to_format": to_format,
        "tool": tool,
        "file_argument": file_argument,
        "make_default": make_default,
    }
    return validate_body(MediaConversionDeclare, given, "conversion")


@operation(summary="List the media formats", tags=["media-formats"], response_model=MediaFormatListView)
async def list_media_formats() -> MediaFormatListView:
    """The formats a conversion or a place's line may name, each with its label and the kind of media it is."""
    return MediaFormatListView(items=offered_formats())


@operation(summary="List the media conversions", tags=["media-formats"], response_model=MediaConversionListView)
async def list_media_conversions() -> MediaConversionListView:
    """Every conversion for everyone, then the caller's own; nobody is given another person's.

    ``loaded`` says that the conversion's tool is registered in the deployment, ``in_reach`` that the tool
    is in the caller's reach.
    """
    return MediaConversionListView(items=await _as_read(await list_conversions(acting_owner())))


@operation(
    summary="Declare a media conversion for everyone",
    tags=["media-formats"],
    errors=[BadRequestError, ForbiddenError, NotFoundError, ConflictError, NotSupportedError],
    request_model=MediaConversionDeclare,
    response_model=MediaConversion,
)
async def declare_media_conversion(
    from_format: str, to_format: str, tool: str, file_argument: str | None = None, make_default: bool = False
) -> MediaConversion:
    """Declare for everyone that ``tool`` turns ``from_format`` into ``to_format``. Administrators only.

    ``file_argument`` names the tool's argument that takes the file, needed where several can. The first
    tool of a pair is its default; a later one becomes it with ``make_default``. A tool that does not fit,
    or that is not shared with everyone, is refused.
    """
    require_admin(await resolve_caller())
    return await _declare(None, _declaration(from_format, to_format, tool, file_argument, make_default))


@operation(
    summary="Set the default media conversion for everyone",
    tags=["media-formats"],
    errors=[BadRequestError, ForbiddenError, NotFoundError, NotSupportedError],
    request_model=MediaConversionDefault,
    response_model=MediaConversion,
)
async def set_default_media_conversion(from_format: str, to_format: str, tool: str) -> MediaConversion:
    """Make ``tool`` the default of the pair in the list for everyone. Administrators only.

    A preset, or a tool behind a connector, that is not shared with everyone is refused.
    """
    require_admin(await resolve_caller())
    _require_store()
    declared = {(each.from_format, each.to_format, each.tool) for each in await list_conversions(None)}
    if (from_format, to_format, tool) not in declared:
        raise _not_declared(None, from_format, to_format, tool)
    await check_everyone_may_run(tool)
    return await _set_default(None, from_format, to_format, tool)


@operation(
    summary="Remove a media conversion for everyone",
    tags=["media-formats"],
    destructive=True,
    errors=[ForbiddenError, NotFoundError, NotSupportedError],
    response_model=MediaConversionRemoved,
)
async def remove_media_conversion(from_format: str, to_format: str, tool: str) -> MediaConversionRemoved:
    """Remove ``tool`` from the pair in the list for everyone. Administrators only.

    Where it was the pair's default, the one declared first among the others becomes it.
    """
    require_admin(await resolve_caller())
    _require_store()
    return await _remove(None, from_format, to_format, tool)


@operation(
    summary="Declare a media conversion of your own",
    tags=["media-formats"],
    errors=[BadRequestError, NotFoundError, ConflictError, NotSupportedError],
    request_model=MediaConversionDeclare,
    response_model=MediaConversion,
)
async def declare_my_media_conversion(
    from_format: str, to_format: str, tool: str, file_argument: str | None = None, make_default: bool = False
) -> MediaConversion:
    """Declare in the caller's own list that ``tool`` turns ``from_format`` into ``to_format``.

    It counts on the places the caller owns, before the one for everyone. ``file_argument`` names the
    tool's argument that takes the file, needed where several can. The first tool of a pair is its default;
    a later one becomes it with ``make_default``.
    """
    return await _declare(_acting_principal(), _declaration(from_format, to_format, tool, file_argument, make_default))


@operation(
    summary="Set the default media conversion of your own",
    tags=["media-formats"],
    errors=[NotFoundError, NotSupportedError],
    request_model=MediaConversionDefault,
    response_model=MediaConversion,
)
async def set_default_my_media_conversion(from_format: str, to_format: str, tool: str) -> MediaConversion:
    """Make ``tool`` the default of the pair in the caller's own list."""
    _require_store()
    return await _set_default(_acting_principal(), from_format, to_format, tool)


@operation(
    summary="Remove a media conversion of your own",
    tags=["media-formats"],
    destructive=True,
    errors=[NotFoundError, NotSupportedError],
    response_model=MediaConversionRemoved,
)
async def remove_my_media_conversion(from_format: str, to_format: str, tool: str) -> MediaConversionRemoved:
    """Remove ``tool`` from the pair in the caller's own list.

    Where it was the pair's default, the one declared first among the others becomes it.
    """
    _require_store()
    return await _remove(_acting_principal(), from_format, to_format, tool)


# -- the places --------------------------------------------------------------


async def _check_admitted(asked: Callable[..., Awaitable[object]], **path_arguments: object) -> None:
    """Refuse a caller the route of the operation ``asked`` does not admit."""
    await check(get_execution_identity() or CallerIdentity(), operation_metadata_of(asked), path_arguments)


async def _is_admitted(asked: Callable[..., Awaitable[object]], **path_arguments: object) -> bool:
    try:
        await _check_admitted(asked, **path_arguments)
    except PermissionDeniedError:
        return False
    return True


async def _editable(kind: ConversionPlaceKind, place: ConversionPlaceRecord) -> bool:
    return acting_owns(place.ownership) and await _is_admitted(
        kind.save_operation, **{kind.save_name_argument: place.name}
    )


def _place_line(
    owner: str, line: ConversionLine, defaults: DefaultConversions, loaded: Collection[str]
) -> ConversionPlaceLine:
    default = defaults.counting_for(owner, line.from_format, line.to_format)
    tool = None if default is None else default.tool
    return ConversionPlaceLine(
        from_format=line.from_format, to_format=line.to_format, tool=tool, loaded=tool is not None and tool in loaded
    )


async def _place_rows(
    places: Sequence[tuple[ConversionPlaceKind, ConversionPlaceRecord, bool]], owner_names: Mapping[str, str]
) -> list[ConversionPlace]:
    """The rows of ``places``, each given with whether it is editable, over one read of the conversions.

    An owner ``owner_names`` does not hold is named by their id.
    """
    defaults = await read_defaults({place.ownership.owner for _, place, _ in places})
    loaded = await registered_tools(instance.app, (default.tool for default in defaults.by_list.values()))
    return [
        ConversionPlace(
            kind=kind.kind.key,
            name=place.name,
            owner=place.ownership.owner,
            owner_display_name=owner_names.get(place.ownership.owner, place.ownership.owner),
            conversions=[_place_line(place.ownership.owner, line, defaults, loaded) for line in place.conversions],
            editable=editable,
            target=place.target,
        )
        for kind, place, editable in places
    ]


@operation(summary="List the places that convert files", tags=["media-formats"], response_model=ConversionPlaceListView)
async def list_conversion_places() -> ConversionPlaceListView:
    """Every place in the caller's reach that can hand a file on, with the lines set on it.

    A line's ``tool`` is the default that counts for the place's owner, null where the pair has no
    conversion. ``editable`` says that the caller may set the lines. A kind of place whose own list the
    caller may not read gives no row.
    """
    places = [
        (kind, place, await _editable(kind, place))
        for kind in conversion_place_kinds()
        if await _is_admitted(kind.list_operation)
        for place in await kind.list_in_reach()
    ]
    if not places:
        return ConversionPlaceListView(items=[])
    return ConversionPlaceListView(items=await _place_rows(places, await principal_display_names()))


@operation(
    summary="Set which files a place converts",
    tags=["media-formats"],
    reload_gated=True,
    errors=[
        BadRequestError,
        PermissionDeniedError,
        NotFoundError,
        RecordOutOfReachError,
        OwnerEndedError,
        ConflictError,
        NotSupportedError,
        OperationFailedError,
        CompletionOwedError,
        ValidationRejectedError,
    ],
    request_model=PlaceConversionsBody,
    response_model=ConversionPlace,
)
async def set_place_conversions(kind: str, name: str, conversions: list[ConversionLine]) -> ConversionPlace:
    """Set the lines of the caller's place ``name`` of ``kind``, all of them; an empty list takes them away.

    Nothing else of the place changes. The caller must be admitted to the place's own save; a name no
    record holds is never created.
    """
    lines = validate_body(PlaceConversionsBody, {"conversions": conversions}, "place's conversions").conversions
    place_kind = conversion_place_kind(kind)
    if place_kind is None:
        raise NotFoundError(f"kind {kind} is not a kind of place that converts files")
    await _check_admitted(place_kind.save_operation, **{place_kind.save_name_argument: name})
    try:
        check_lines(lines)
    except ConversionLinesRefusedError as exc:
        raise BadRequestError(str(exc)) from exc
    written = await place_kind.write_lines(name, lines)
    owner = written.ownership.owner
    return (await _place_rows([(place_kind, written, True)], {owner: await shown_principal_name(owner)}))[0]
