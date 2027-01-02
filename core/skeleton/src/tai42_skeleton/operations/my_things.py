"""Everything the caller owns, of every registered kind, each kind read through its registration alone."""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict
from tai42_contract.ownership import KindNoun, OwnedKindRegistration, OwnedRecord

from tai42_skeleton.app import instance
from tai42_skeleton.operations._paging import kind_name_position
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.team_things import TeamThingCursorView
from tai42_skeleton.ownership.check import records_in_reach
from tai42_skeleton.ownership.settings import ownership_view_settings
from tai42_skeleton.ownership.standing import acting_owner

# A route template's parameter, with the converter it declares.
_PATH_PARAMETER = re.compile(r"\{[^{}:]+(?::([^{}]+))?\}")


class MyThingsQuery(BaseModel):
    """The view's query: one ``kind``, and the previous page's ``next``."""

    model_config = ConfigDict(extra="forbid")

    kind: str | None = None
    after_kind: str | None = None
    after_name: str | None = None


class MyThingKindView(BaseModel):
    """A registered kind: its key, its noun and its share route's template, ``None`` where it registers none."""

    kind: str
    noun: KindNoun
    share_route: str | None


class MyThingView(BaseModel):
    """One record the caller owns.

    ``name`` is the key its kind's routes address it by and ``label`` what the kind's own list
    shows first of it. ``shared_with`` is ``None`` for a private record and ``*`` for one shared
    with everyone. ``share_path`` and ``unshare_path`` are its kind's own routes with the name
    filled in, ``None`` where the kind registers none.
    """

    kind: str
    noun: KindNoun
    name: str
    label: str
    enabled: bool
    shared_with: list[str] | Literal["*"] | None
    share_path: str | None
    unshare_path: str | None


class MyThingsPageView(BaseModel):
    """One page of the caller's things, beside every registered kind."""

    kinds: list[MyThingKindView]
    items: list[MyThingView]
    next: TeamThingCursorView | None


def _view(registration: OwnedKindRegistration, name: str, record: OwnedRecord) -> MyThingView:
    share_path = unshare_path = None
    if registration.share_route is not None:
        # Only a ``path`` parameter spans segments; in any other the name's slash is data of its one segment.
        share_path = _PATH_PARAMETER.sub(
            lambda parameter: quote(name, safe="/" if parameter[1] == "path" else ""), registration.share_route
        )
        unshare_path = f"{share_path.removesuffix('/share')}/unshare"
    return MyThingView(
        kind=registration.kind.key,
        noun=registration.kind.noun,
        name=name,
        label=registration.label(record) if registration.label is not None else name,
        enabled=record.enabled,
        shared_with=record.shared_with,
        share_path=share_path,
        unshare_path=unshare_path,
    )


@operation(
    summary="List everything you own",
    tags=["ownership"],
    errors=[BadRequestError, OperationFailedError],
    query_model=MyThingsQuery,
    response_model=MyThingsPageView,
)
async def list_my_things(
    kind: str | None = None, after_kind: str | None = None, after_name: str | None = None
) -> MyThingsPageView:
    """One page of the caller's own records of every registered kind, in kind then name order.

    ``kind`` narrows to one kind's; ``after_kind`` and ``after_name`` are the previous page's
    ``next`` and are given together. ``kinds`` lists every registered kind on every page.
    """
    owner = acting_owner()
    if owner is None:
        raise OperationFailedError("no principal acts, so nobody's things are listed")
    after = kind_name_position(after_kind, after_name)
    registrations = instance.app.ownership.registrations()
    registered = {registration.kind.key for registration in registrations}
    for key in (kind, after_kind):
        if key is not None and key not in registered:
            raise BadRequestError(f"kind {key} is not a registered kind")
    kinds = [
        MyThingKindView(kind=one.kind.key, noun=one.kind.noun, share_route=one.share_route) for one in registrations
    ]
    size = ownership_view_settings().page_size
    items: list[MyThingView] = []
    last: TeamThingCursorView | None = None
    for registration in registrations:
        key = registration.kind.key
        if (kind is not None and key != kind) or (after is not None and key < after[0]):
            continue
        rows = await registration.list_by_owner(owner)
        names = sorted(row.name for row in rows if after is None or (key, row.name) > after)
        listed = names[: size - len(items)]
        if listed:
            named = await registration.records_named(listed)
            records = dict(await records_in_reach(named))
            items.extend(_view(registration, name, records[name]) for name in listed if name in records)
            last = TeamThingCursorView(kind=key, name=listed[-1])
        if len(names) > len(listed):
            return MyThingsPageView(kinds=kinds, items=items, next=last)
    return MyThingsPageView(kinds=kinds, items=items, next=None)
