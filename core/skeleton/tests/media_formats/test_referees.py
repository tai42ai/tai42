"""The media conversions that hold a tool's name: what the acting principal is told, and the acts they refuse."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

import pytest
from tai42_contract.media_formats import MediaConversionRecord
from tai42_contract.presets import PRESET_KIND
from tai42_contract.tools import ReferenceHolder

from tai42_skeleton.access_control import management
from tai42_skeleton.app import instance
from tai42_skeleton.config.service.selection_holders import unpick_holders
from tai42_skeleton.media_formats.referees import media_conversion_referee
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.holders import JudgedConfig, account_end_holders, served_names
from tai42_skeleton.operations.presets.create import create_preset
from tai42_skeleton.operations.presets.delete import delete_preset
from tai42_skeleton.operations.presets.read import preset_referees
from tai42_skeleton.operations.presets.rename import rename_preset
from tai42_skeleton.operations.reference_graph import StoredPresets
from tai42_skeleton.ownership.end_rows import RemovedNames

from .._coroutine_running import run_within
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.caller_reach import bound_caller
from .._fakes.mcp_surface import clean_server, presets_and_tools_removed_after
from .._fakes.media_conversions import conversion, serve_conversions
from .._fakes.mounted_deployment import MountedDeployment, deployment
from .._fakes.owned_tools import PRESET_WITH_BRANCH, RELAY_TOOLS, bind_preset, serve_relay
from .._fakes.ownership_check import every_role_reads_every_feature

__all__ = ["clean_server", "deployment", "presets_and_tools_removed_after"]

pytestmark = pytest.mark.usefixtures("process_app_bound", clean_server.__name__)

_ACCOUNTS = {"alice": False, "bob": False, "carol": False, "dave": True}
_OCR = frozenset({"acme_ocr"})


@pytest.fixture(autouse=True)
def _referees_reset() -> Iterator[None]:
    yield
    instance.app._rename_referee_registry.reset()
    instance.app._delete_referee_registry.reset()


@pytest.fixture
def accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Access control on over the accounts of alice, bob and carol, enabled, and dave's, disabled."""

    async def list_principals() -> list[dict[str, Any]]:
        return [{"user_id": user_id, "disabled": disabled} for user_id, disabled in _ACCOUNTS.items()]

    every_role_reads_every_feature(monkeypatch)
    monkeypatch.setattr(management, "list_principals", list_principals)


async def _told(caller: str | None, *names: str, owner: str | None = None) -> dict[str, list[str]]:
    """What ``caller`` is told of the conversions by each of ``names``."""
    with bound_caller_identity(caller, owner=owner):
        answer = await media_conversion_referee(frozenset(names))
    return {name: [holder.summary for holder in holders] for name, holders in answer.items()}


@pytest.mark.usefixtures("accounts")
async def test_an_own_conversion_and_one_for_everyone_are_told_by_their_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(
        monkeypatch, conversion(None, "acme_ocr"), conversion("alice", "acme_ocr"), conversion("alice", "other")
    )
    with bound_caller_identity("alice"):
        answer = await media_conversion_referee(_OCR)
    assert answer == {
        "acme_ocr": [
            ReferenceHolder(
                kind="media conversion",
                tag="media-formats",
                name="PDF to Text",
                locator={"list": "own", "tool": "acme_ocr"},
                summary="your conversion PDF to Text uses 'acme_ocr'",
            ),
            ReferenceHolder(
                kind="media conversion",
                tag="media-formats",
                name="PDF to Text",
                locator={"list": "everyone", "tool": "acme_ocr"},
                summary="conversion PDF to Text for everyone uses 'acme_ocr'; an administrator can remove it",
            ),
        ]
    }


@pytest.mark.usefixtures("accounts")
async def test_a_format_without_a_label_is_told_as_its_media_type(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(monkeypatch, conversion("alice", "acme_ocr", from_format="application/x-acme"))
    assert await _told("alice", "acme_ocr") == {
        "acme_ocr": ["your conversion application/x-acme to Text uses 'acme_ocr'"]
    }


@pytest.mark.usefixtures("accounts")
@pytest.mark.parametrize(
    ("owners", "summary"),
    [
        (["alice"], "1 conversion of others uses 'acme_ocr'; only they can remove it"),
        (["alice", "carol"], "2 conversions of others use 'acme_ocr'; only they can remove them"),
    ],
)
async def test_other_people_s_own_are_a_number_that_names_nobody(
    monkeypatch: pytest.MonkeyPatch, owners: list[str], summary: str
) -> None:
    serve_conversions(monkeypatch, *(conversion(owner, "acme_ocr") for owner in owners))
    with bound_caller_identity("bob"):
        answer = await media_conversion_referee(_OCR)
    assert answer == {
        "acme_ocr": [
            ReferenceHolder(
                kind="media conversion",
                tag="media-formats",
                name="acme_ocr",
                locator={"count": len(owners)},
                summary=summary,
            )
        ]
    }


@pytest.mark.usefixtures("accounts")
async def test_the_own_of_a_disabled_and_of_an_absent_account_hold_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(monkeypatch, conversion("dave", "acme_ocr"), conversion("gone", "acme_ocr"))
    assert await _told("bob", "acme_ocr") == {}


@pytest.mark.usefixtures("accounts")
async def test_a_key_is_told_its_owner_s_conversion(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(monkeypatch, conversion("alice", "acme_ocr"))
    assert await _told("alice-key", "acme_ocr", owner="alice") == {
        "acme_ocr": ["your conversion PDF to Text uses 'acme_ocr'"]
    }


@pytest.mark.usefixtures("accounts")
async def test_with_nobody_acting_every_own_conversion_is_another_s(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(monkeypatch, conversion("alice", "acme_ocr"))
    assert await _told(None, "acme_ocr") == {
        "acme_ocr": ["1 conversion of others uses 'acme_ocr'; only they can remove it"]
    }


@pytest.mark.usefixtures("ownership_gate_off")
async def test_with_access_control_off_the_one_principal_s_own_alone_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_accounts() -> list[dict[str, Any]]:
        raise AssertionError("the accounts were read")

    monkeypatch.setattr(management, "list_principals", no_accounts)
    serve_conversions(monkeypatch, conversion("deployment", "acme_ocr"), conversion("alice", "acme_ocr"))
    assert await _told(None, "acme_ocr") == {"acme_ocr": ["your conversion PDF to Text uses 'acme_ocr'"]}


# -- the owner of the record behind the tool -----------------------------------------------------


def _of_everybody(tool: str, branch: str) -> list[MediaConversionRecord]:
    """The own conversions of alice, bob and dave by ``tool``, and those of alice and carol by its ``branch``."""
    return [
        *(conversion(owner, tool) for owner in ("alice", "bob", "dave")),
        *(conversion(owner, branch) for owner in ("alice", "carol")),
    ]


async def _assert_the_owner_s_own_is_told_to_the_owner_alone(tool: str, branch: str) -> None:
    def own(name: str) -> str:
        return f"your conversion PDF to Text uses {name!r}"

    def another_s(name: str) -> str:
        return f"1 conversion of others uses {name!r}; only they can remove it"

    assert await _told("alice", tool, branch) == {
        tool: [own(tool), another_s(tool)],
        branch: [own(branch), another_s(branch)],
    }
    assert await _told("bob", tool, branch) == {tool: [own(tool)], branch: [another_s(branch)]}
    assert await _told("carol", tool, branch) == {tool: [another_s(tool)], branch: [own(branch)]}


@pytest.mark.usefixtures("accounts", "versioning_pg", presets_and_tools_removed_after.__name__)
def test_the_own_conversion_of_a_preset_s_owner_is_no_holder_to_another(monkeypatch: pytest.MonkeyPatch) -> None:
    serve_conversions(monkeypatch, *_of_everybody("p", "p_exta"))

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["bob", "carol"])
        await _assert_the_owner_s_own_is_told_to_the_owner_alone("p", "p_exta")

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("accounts")
def test_the_own_conversion_of_a_connector_s_owner_is_no_holder_to_another(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_relay(deployment, visibility="shared", shared_with=["bob", "carol"])
    serve_conversions(monkeypatch, *_of_everybody(*RELAY_TOOLS))

    async def body() -> None:
        await _assert_the_owner_s_own_is_told_to_the_owner_alone(*RELAY_TOOLS)

    run_within(deployment.serving(), body)


@pytest.mark.usefixtures("accounts", "versioning_pg", presets_and_tools_removed_after.__name__)
def test_the_removal_of_a_preset_s_owner_counts_the_others_own_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def live(_op_name: str) -> JudgedConfig:
        return JudgedConfig(presets=StoredPresets({}), settings_references=(), tool_extensions={})

    async def depends_on_p() -> list[str]:
        served = await served_names(PRESET_KIND.key, ["p"])
        assert served == {"p": ["p", "p_exta"]}
        removed = RemovedNames(kind=PRESET_KIND.key, noun="presets", names=["p"], served_names=served)
        with bound_caller(monkeypatch, admin=True):
            found = await account_end_holders([removed], own=(), live_judged_config=live)
        return [holder.summary for holder in found.get((PRESET_KIND.key, "p"), [])]

    async def body() -> None:
        await bind_preset(visibility="shared", shared_with=["carol"])
        instance.app._delete_referee_registry.reset()
        instance.app.tools.register_delete_referee(media_conversion_referee)
        serve_conversions(monkeypatch, conversion("alice", "p"), conversion("alice", "p_exta"))
        assert await depends_on_p() == []
        serve_conversions(monkeypatch, conversion("alice", "p"), conversion("carol", "p_exta"))
        assert await depends_on_p() == ["1 conversion of others uses 'p_exta'; only they can remove it"]

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


# -- the acts a conversion refuses ---------------------------------------------------------------


@pytest.mark.usefixtures(
    "ownership_gate_off", "admin_caller", "versioning_pg", presets_and_tools_removed_after.__name__
)
@pytest.mark.parametrize("action", ["rename", "delete"])
@pytest.mark.parametrize("held", ["p", "p_exta"], ids=["the-preset", "a-branch"])
@pytest.mark.parametrize(
    ("owner", "told"),
    [
        ("deployment", "your conversion PDF to Text uses {!r}"),
        (None, "conversion PDF to Text for everyone uses {!r}; an administrator can remove it"),
    ],
    ids=["own", "everyone"],
)
def test_a_preset_a_conversion_names_is_not_renamed_or_deleted_and_the_preview_says_so(
    monkeypatch: pytest.MonkeyPatch, action: Literal["rename", "delete"], held: str, owner: str | None, told: str
) -> None:
    async def act() -> None:
        if action == "rename":
            await rename_preset(name="p", new_name="p2")
        else:
            await delete_preset("p")

    async def body() -> None:
        await create_preset(
            name="p", base_tool="vault", description="d", fixed_kwargs={}, extensions=[["exta"]], output_schema=None
        )
        serve_conversions(monkeypatch, conversion(owner, held))
        preview = await preset_referees(name="p", action=action)
        assert [holder["summary"] for holder in preview["holders"]] == [told.format(held)]
        with pytest.raises(ConflictError) as caught:
            await act()
        assert f"- {told.format(held)}\n" in caught.value.message
        assert instance.app.preset_manager.is_registered("p")

        serve_conversions(monkeypatch)
        await act()
        assert not instance.app.preset_manager.is_registered("p")

    run_within(instance.app.app_context(PRESET_WITH_BRANCH), body)


@pytest.mark.usefixtures("accounts")
def test_a_connector_s_tool_a_conversion_names_is_still_used_where_it_would_leave(
    deployment: MountedDeployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one read behind a connector's rename and a tool taken out of those a connector or a server offers."""
    serve_relay(deployment)
    tool, branch = RELAY_TOOLS
    serve_conversions(monkeypatch, conversion("alice", branch))
    config = JudgedConfig(
        presets=StoredPresets({}),
        settings_references=(),
        tool_extensions={},
        stored_extensions={tool: [["plainwrap"]]},
    )

    async def body() -> None:
        with bound_caller_identity("alice"):
            used = await unpick_holders([tool], config)
        assert [holder.summary for holder in used[tool]] == [f"your conversion PDF to Text uses {branch!r}"]

    run_within(deployment.serving(), body)
