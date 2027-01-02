"""The making of a publication: the one way every write makes one, and the operation that makes it with no content."""

from __future__ import annotations

from tai42_contract.ownership import OwnerEndedError, OwnerUnboundError
from tai42_contract.publications import (
    PUBLICATION_KIND,
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
)
from tai42_contract.versioning.errors import DocumentExistsError
from tai42_kit.utils.unset import without_unset

from tai42_skeleton.operations.adapter import validate_body
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import (
    BadRequestError,
    ConflictError,
    LimitReachedError,
    NotSupportedError,
    OperationFailedError,
)
from tai42_skeleton.operations.limits.count_lock import person_count_lock
from tai42_skeleton.operations.limits.effective import EffectiveLimits, effective_limits
from tai42_skeleton.operations.presets.versions import LEFT_OUT
from tai42_skeleton.operations.publications.name_taken import name_taken
from tai42_skeleton.operations.publications.settings_checks import (
    SettingsWithRunsAs,
    accepted_settings,
    refuse_unknown_kind,
    runs_as_fields,
)
from tai42_skeleton.operations.publications.views import PublicationView, publication_view
from tai42_skeleton.ownership.standing import creating_owner, owned_create
from tai42_skeleton.publications.bodies import APP_KIND, empty_body
from tai42_skeleton.publications.names import check_name
from tai42_skeleton.publications.ownership import count_owned_apps, count_owned_publications
from tai42_skeleton.publications.store import PublicationRecord, publication_store


class PublicationCreate(SettingsWithRunsAs):
    """What a person gives to make a publication; a setting left out has its default."""

    name: str
    kind: str


async def _refuse_over_limits(limits: EffectiveLimits, kind: str) -> None:
    """Refuse one more publication of ``kind`` than the person may own."""
    owners = limits.person.principal_ids
    owned, most = await count_owned_publications(owners), limits.values.max_publications
    if owned >= most:
        raise LimitReachedError(f"you have {owned} of {most} publications")
    if kind != APP_KIND:
        return
    apps, most_apps = await count_owned_apps(owners), limits.values.max_apps
    if apps >= most_apps:
        raise LimitReachedError(f"you have {apps} of {most_apps} apps")


async def new_publication(
    name: str, first: PublicationVersionBody, *, settings: PublicationSettings, runs_as: str | None = None
) -> PublicationRecord:
    """Make the publication ``name`` of the acting principal, ``first`` its version 1 and the live one.

    ``settings`` are already accepted. Its tools run as ``runs_as``, a key of the owner's, or as the owner's own
    account where none is given. The name, the kind and the person's limits are asked here, before anything is
    written.
    """
    check_name(name)
    refuse_unknown_kind(first.kind)
    async with owned_create(PUBLICATION_KIND) as owner:
        ownership = PublicationOwnership.model_validate({"owner": owner, **await runs_as_fields(runs_as, owner)})
        limits = await effective_limits(owner)
        async with person_count_lock(limits.person):
            await _refuse_over_limits(limits, first.kind)
            try:
                return await publication_store().create(name, first, ownership, settings)
            except DocumentExistsError as exc:
                raise name_taken(name) from exc


@operation(
    summary="Create a publication",
    tags=["publications"],
    errors=[
        BadRequestError,
        ConflictError,
        LimitReachedError,
        NotSupportedError,
        OperationFailedError,
        OwnerEndedError,
        OwnerUnboundError,
    ],
    request_model=PublicationCreate,
    response_model=PublicationView,
)
async def create_publication(
    name: str,
    kind: str,
    tools: list[str] = LEFT_OUT,
    runs_as: str | None = None,
    domain: str | None = None,
    sandbox_profile: str | None = None,
    target: str | None = None,
) -> PublicationView:
    """Make the publication ``name`` with nothing published in it yet: its address is reserved from now on.

    ``kind`` is ``files``, ``app`` or a page kind's name, and is not changed later. A page kind takes its ``target``
    here, and its address serves the page at once. ``sandbox_profile`` is an app's alone; ``domain`` is a domain of
    your own that serves the publication too. Send tools as the whole list; a setting left out stays as it is.
    Inside a session, a tool you add must be one this session can call. Visitors of the page call the tools as the
    owner: as runs_as, a key of the owner's, or as the owner's account.
    """
    sent = validate_body(
        SettingsWithRunsAs,
        without_unset(
            {"tools": tools, "runs_as": runs_as, "domain": domain, "sandbox_profile": sandbox_profile, "target": target}
        ),
        "publication",
    )
    accepted = await accepted_settings(kind, sent, owner=creating_owner(PUBLICATION_KIND), held_tools=())
    settings = PublicationSettings.model_validate(accepted)
    record = await new_publication(name, empty_body(kind), settings=settings, runs_as=runs_as)
    return await publication_view(record)


__all__ = ["PublicationCreate", "create_publication", "new_publication"]
