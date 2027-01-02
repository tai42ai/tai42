"""The read of a published app: the state of the sandbox its live version runs in, and of its test version's."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel
from tai42_contract.ownership import OwnershipAct

from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, NotSupportedError
from tai42_skeleton.operations.ownership_acts import USE_ERRORS
from tai42_skeleton.publications.app_lanes import LaneState, LaneStateWord, lane_state
from tai42_skeleton.publications.bodies import APP_KIND
from tai42_skeleton.publications.previews import version_under_test
from tai42_skeleton.publications.reach import reached_publication
from tai42_skeleton.publications.settings_store import publication_settings_store
from tai42_skeleton.publications.store import PublicationRecord


class AppLaneView(BaseModel):
    """One sandbox of an app: its state, the version it is to run, what it holds and its last start.

    ``held_version`` is the version whose files stand whole in it, none where no version's do, ``held_profile``
    the profile it was last brought up with, none the deployment's default. ``started_at``, ``start_error`` and
    ``start_output`` are the last start's.
    """

    state: LaneStateWord
    version: int | None
    held_version: int | None
    held_profile: str | None
    started_at: datetime | None
    start_error: str | None
    start_output: str | None


class PublicationAppView(BaseModel):
    """An app's two sandboxes, and the sandbox profile its settings name, none the deployment's default."""

    live: AppLaneView
    test: AppLaneView
    sandbox_profile: str | None


def live_app_version(record: PublicationRecord) -> int | None:
    """The version the live sandbox of the app ``record`` is to run; ``None`` while the live one has no files."""
    return None if record.live.body.files is None else record.live.version


def _lane_view(state: LaneState) -> AppLaneView:
    return AppLaneView.model_validate(state, from_attributes=True)


@operation(
    summary="Get a published app's state",
    tags=["publications"],
    errors=[BadRequestError, NotSupportedError, *USE_ERRORS],
    response_model=PublicationAppView,
)
async def get_publication_app(name: str) -> PublicationAppView:
    """The state of the app ``name``'s live and test sandboxes, each with its last start and that start's output."""
    record = await reached_publication(name, OwnershipAct.READ)
    kind = record.live.body.kind
    if kind != APP_KIND:
        raise BadRequestError(f"a {kind} publication has no app")
    row = await publication_settings_store().get(record.document_id)
    under_test = await version_under_test(record, row)
    test_version = None if under_test is None else under_test.version
    return PublicationAppView(
        live=_lane_view(await lane_state(record.document_id, "live", version=live_app_version(record))),
        test=_lane_view(await lane_state(record.document_id, "test", version=test_version)),
        sandbox_profile=row.settings.sandbox_profile,
    )


__all__ = ["AppLaneView", "PublicationAppView", "get_publication_app", "live_app_version"]
