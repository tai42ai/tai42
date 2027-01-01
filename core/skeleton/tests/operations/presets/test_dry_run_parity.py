"""Each dry run answers what its write answers: a draft the write refuses is an invalid verdict in the write's
own words, one it takes is valid, and the dry run stores nothing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.conversations import ApiConversationRoute, ConversationRoute, ConversationRouteCreate
from tai42_contract.media_formats import ConversionLine
from tai42_contract.ownership import RecordDisabledError, RecordOutOfReachError
from tai42_contract.presets import PresetBody
from tai42_contract.secrets import SECRET_PLACEHOLDER
from tai42_contract.states.binding import StateBinding
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.ownership import STATE_KIND

import tai42_skeleton.conversations as conversations
from tai42_skeleton.app import instance
from tai42_skeleton.app.facets.states import StatesFacet
from tai42_skeleton.operations import BadRequestError, ConflictError
from tai42_skeleton.operations import presets as preset_ops
from tai42_skeleton.operations.errors import ForbiddenError
from tai42_skeleton.operations.presets import authoring
from tai42_skeleton.tools import binding_save

from ..._fakes.binding_save_seam import admit_every_state
from ..._fakes.conversation_operations import serve_operations_manager
from .conftest import _create, _manifest

_BINDING = StateBinding.model_validate({"states": [{"state": "status", "subject_expr": {"content": ".x"}}]})


async def _refusal(write: Awaitable[Any]) -> str:
    with pytest.raises((BadRequestError, ConflictError, ForbiddenError)) as caught:
        await write
    return caught.value.message


async def _assert_version_refused_alike(name: str, **draft: Any) -> str:
    """The save's refusal of ``draft``, once the dry run answered the same and neither stored a version."""
    before = [row["version"] for row in await preset_ops.list_versions(name=name)]
    verdict = await preset_ops.validate_version(name=name, **draft)
    refusal = await _refusal(preset_ops.save_version(name=name, **draft))
    assert verdict == {"valid": False, "error": refusal}
    assert [row["version"] for row in await preset_ops.list_versions(name=name)] == before
    return refusal


async def _assert_create_refused_alike(**draft: Any) -> str:
    verdict = await preset_ops.validate_preset(**draft)
    refusal = await _refusal(preset_ops.create_preset(**{"extensions": [], "output_schema": None, **draft}))
    assert verdict == {"valid": False, "error": refusal}
    return refusal


@pytest.fixture
def _a_route_refusing_bad_units(monkeypatch: pytest.MonkeyPatch) -> None:
    route: ConversationRoute = ApiConversationRoute(
        owner="svc",
        route_name="rp",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="p",
        runs_as="svc",
        callback_url="https://example.com/cb",
        runs_as_fingerprint="fp-1",
    )

    async def list_routes() -> tuple[dict[str, ConversationRoute], int]:
        return {"rp": route}, 0

    manager = SimpleNamespace(list_routes=list_routes, durable=True)
    monkeypatch.setattr(conversations, "get_conversations_manager", lambda: manager)
    serve_operations_manager(monkeypatch, lambda: manager)


async def _refuse_bad_units(route: ConversationRouteCreate, candidate: PresetBody | None) -> list[str]:
    if candidate is not None and candidate.fixed_kwargs.get("units") == "bad":
        return [f"target {route.target_name!r} bakes bad units"]
    return []


@pytest.mark.usefixtures("versioning_pg", "access_control_off", "_a_route_refusing_bad_units")
async def test_a_version_a_bound_route_cannot_run_is_refused() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", fixed_kwargs={"units": "good"})
        instance.app.conversations.register_target_validator("tool", "weather", _refuse_bad_units)
        refusal = await _assert_version_refused_alike("p", fixed_kwargs={"units": "bad"})
        assert "route 'rp', bound to preset 'p'" in refusal
        assert await preset_ops.validate_version(name="p", fixed_kwargs={"units": "fine"}) == {
            "valid": True,
            "error": None,
        }


@pytest.fixture
def fence_the_base_from_the_caller(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    async def caller() -> Any:
        return SimpleNamespace(is_admin=False, user_id="alice")

    def fence() -> None:
        monkeypatch.setattr(instance.app.presets, "registration_tier", lambda _base: "fenced")
        monkeypatch.setattr(authoring, "resolve_caller", caller)

    return fence


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_over_a_fenced_base_is_refused_to_a_caller_who_is_no_admin(
    fence_the_base_from_the_caller: Callable[[], None],
) -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p")
        fence_the_base_from_the_caller()
        await _assert_version_refused_alike("p", description="new")
        await _assert_create_refused_alike(name="q", base_tool="weather", description="d", fixed_kwargs={})


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_whose_branch_takes_a_held_name_is_refused() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p")
        await _create("p_exta")
        assert await _assert_version_refused_alike("p", extensions=[["exta"]]) == "p_exta is taken by preset p_exta"
        assert await preset_ops.validate_version(name="p", extensions=[["extb"]]) == {"valid": True, "error": None}


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_keeping_its_own_branches_is_accepted() -> None:
    async with instance.app.app_context(_manifest()):
        await _create("p", extensions=[["exta"]])
        assert await preset_ops.validate_version(name="p", description="new") == {"valid": True, "error": None}
        assert (await preset_ops.save_version(name="p", description="new"))["version"] == 2


@pytest.mark.usefixtures("versioning_pg")
async def test_the_binding_judged_is_the_one_the_version_will_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_every_state(monkeypatch)
    async with instance.app.app_context(_manifest()):
        await _create("p")
        seen: list[StateBinding | None] = []

        async def validator(name: str, body: PresetBody) -> list[str]:
            seen.append(body.state_binding)
            return []

        instance.app.presets.register_write_validator("weather", validator)
        drafts: list[dict[str, Any]] = [{"state_binding": _BINDING}, {"description": "new"}, {"state_binding": None}]
        for draft in drafts:
            await preset_ops.validate_version(name="p", **draft)
            await preset_ops.save_version(name="p", **draft)
        assert seen == [_BINDING, _BINDING, _BINDING, _BINDING, None, None]


@pytest.mark.usefixtures("versioning_pg")
async def test_a_carried_binding_is_not_admitted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    admit_every_state(monkeypatch)
    async with instance.app.app_context(_manifest()):
        await _create("p")
        await preset_ops.save_version(name="p", state_binding=_BINDING)

        async def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise StateNotFoundError("state 'status' is not declared")

        monkeypatch.setattr(binding_save, "validate_binding", refuse)
        assert await preset_ops.validate_version(name="p", description="new") == {"valid": True, "error": None}
        assert await preset_ops.validate_version(name="p", state_binding=_BINDING) == {
            "valid": False,
            "error": "invalid state_binding: state 'status' is not declared",
        }


@pytest.mark.usefixtures("versioning_pg")
@pytest.mark.parametrize("refusal", [RecordOutOfReachError, RecordDisabledError])
async def test_a_binding_naming_a_state_the_author_may_not_use_is_an_invalid_draft_and_no_version(
    monkeypatch: pytest.MonkeyPatch, refusal: type[RecordOutOfReachError | RecordDisabledError]
) -> None:
    async def refuse(_facet: StatesFacet, _states: Iterable[str]) -> None:
        raise refusal(STATE_KIND, "status")

    monkeypatch.setattr(StatesFacet, "assert_usable", refuse)
    async with instance.app.app_context(_manifest()):
        await _create("p")
        assert await preset_ops.validate_version(name="p", state_binding=_BINDING) == {
            "valid": False,
            "error": f"invalid state_binding: {refusal(STATE_KIND, 'status')}",
        }
        with pytest.raises(refusal):
            await preset_ops.save_version(name="p", state_binding=_BINDING)


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_sending_the_mask_as_a_value_is_invalid_in_the_create_s_words() -> None:
    async with instance.app.app_context(_manifest()):
        refusal = await _assert_create_refused_alike(
            name="q", base_tool="weather", description="d", fixed_kwargs={"units": SECRET_PLACEHOLDER}
        )
        assert "/units" in refusal
        assert "send the value itself" in refusal


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_of_a_name_no_preset_holds_is_out_of_reach() -> None:
    async with instance.app.app_context(_manifest()):
        with pytest.raises(RecordOutOfReachError):
            await preset_ops.validate_version(name="nope", description="new")


async def test_each_dry_run_without_a_store_is_not_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TAI_DATABASE_DEFAULT_PG_PASSWORD", raising=False)
    async with instance.app.app_context(_manifest()):
        for dry_run in (
            preset_ops.validate_preset(name="p", base_tool="weather"),
            preset_ops.validate_version(name="p", description="new"),
        ):
            with pytest.raises(preset_ops.NotSupportedError):
                await dry_run


@pytest.mark.usefixtures("versioning_pg")
async def test_a_draft_with_two_lines_of_one_from_format_is_refused() -> None:
    pdf = ConversionLine(from_format="application/pdf", to_format="text/plain")
    twice = [pdf, ConversionLine(from_format="application/pdf", to_format="text/csv")]
    refusal = "application/pdf is converted by two lines: a place has one line per from-format"
    async with instance.app.app_context(_manifest()):
        await _create("p")
        assert await _assert_version_refused_alike("p", conversions=twice) == refusal
        draft = {"name": "q", "base_tool": "weather", "description": "d", "fixed_kwargs": {}}
        assert await _assert_create_refused_alike(**draft, conversions=twice) == refusal
        assert await preset_ops.validate_version(name="p", conversions=[pdf]) == {"valid": True, "error": None}
        assert await preset_ops.validate_preset(**draft, conversions=[pdf]) == {"valid": True, "error": None}
