"""A deployment-wide configuration naming a stored file shared with everyone holds the file as it is.

While a setting, a role or a principal's policy names a file shared with ``*``, its owner's edit,
unshare and share with named principals are refused ``409`` with the configurations naming it,
read on the file's record as the act holds it; the act is admitted once none names it. A file
not shared with ``*`` is held by nothing, whatever names it; a key's policy, a preset and a hook
hold no file's sharing.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder

import tai42_skeleton.access_control.roles as roles_module
import tai42_skeleton.access_control.store as ac_store_module
from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.app.template_delete_referees import CONFIGURATION_REFEREES
from tai42_skeleton.operations import ConflictError
from tai42_skeleton.operations import storage as storage_ops
from tai42_skeleton.operations import templates as templates_ops
from tai42_skeleton.tools import holder_kinds

from .._fakes.caller_reach import CALLER, bound_caller, level_route
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._fakes.template_holders import fresh_referees, held_records_shared_with_everyone
from .._fakes.templated_setting import PROMPT_ENV, register_prompted_settings
from .._helpers import recapture_deployment_env

NAMED = "x/named"
PRIVATE = "x/private"


class _Configurations:
    """The roles and the policy rows the configuration referees read, each written by a test."""

    def __init__(self, files: MemoryStoredFileOwnership) -> None:
        self.roles: list[dict[str, Any]] = []
        self.policies: list[tuple[str, dict[str, Any]]] = []
        self.reads_held: list[bool] = []
        self._files = files

    async def list_roles(self) -> list[dict[str, Any]]:
        self.reads_held.append(self._files._locks[NAMED].locked())
        return list(self.roles)

    async def list_conditioned_policies(self) -> list[tuple[str, dict[str, Any]]]:
        return list(self.policies)


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStoredFileOwnership]:
    with tai42_app.bound(instance.build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, NAMED, "v1", owner=CALLER, visibility="shared", shared_with="*")
        stage_stored_file(records, PRIVATE, "v1", owner=CALLER)
        yield records


@pytest.fixture
def configurations(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> _Configurations:
    register_prompted_settings(monkeypatch)
    configured = _Configurations(files)
    monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
    monkeypatch.setattr(roles_module, "role_store", lambda: configured)
    monkeypatch.setattr(ac_store_module, "access_control_store", lambda: configured)
    return configured


@pytest.fixture
def admin(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    with bound_caller(monkeypatch, admin=True):
        yield


def _name(monkeypatch: pytest.MonkeyPatch, resource_id: str) -> None:
    monkeypatch.setenv(PROMPT_ENV, json.dumps({"id": resource_id}))


def _condition(resource_id: str) -> dict[str, Any]:
    return {"id": resource_id}


def _setting_line(resource_id: str = NAMED) -> str:
    return f"- setting '{PROMPT_ENV}' names '{resource_id}' at prompt"


def _held(act: str, *lines: str, tail: str = "change those configurations first") -> str:
    return f"file {NAMED} cannot be {act} — held by:\n" + "\n".join(lines) + f"\n{tail}"


def _upload(text: str) -> Awaitable[Any]:
    return storage_ops.upload_resource(NAMED, content_text=text)


def _upload_template(text: str) -> Awaitable[Any]:
    return templates_ops.upload_template(NAMED, text)


async def _object(resource_id: str = NAMED) -> str:
    provider = instance.app.storage.provider
    assert provider is not None
    return await provider.load(resource_id)


_LOWERING = pytest.mark.parametrize(
    ("lower", "act", "left"),
    [
        (lambda: storage_ops.unshare_resource(NAMED), "unshared", None),
        (lambda: storage_ops.share_resource(NAMED, ["bob"]), "shared with named principals", ["bob"]),
    ],
    ids=["unshare", "share-with-named"],
)


# -- the unshare and the share with named principals --------------------------------------------


@_LOWERING
@pytest.mark.usefixtures("admin")
async def test_a_setting_naming_the_file_refuses_its_lowering_until_its_value_no_longer_names_it(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    lower: Callable[[], Awaitable[Any]],
    act: str,
    left: list[str] | None,
) -> None:
    _name(monkeypatch, NAMED)
    with pytest.raises(ConflictError) as refused:
        await lower()
    assert str(refused.value) == _held(act, _setting_line())
    setting = holder_kinds.SETTING.holder(
        name=PROMPT_ENV,
        locator={"template": NAMED, "site": "prompt"},
        summary=f"setting '{PROMPT_ENV}' names '{NAMED}' at prompt",
    )
    assert refused.value.extra == {"holders": [setting.model_dump()]}
    assert files.records[NAMED].shared_with == "*"

    monkeypatch.delenv(PROMPT_ENV)
    await lower()
    assert files.records[NAMED].shared_with == left


@_LOWERING
@pytest.mark.usefixtures("admin")
async def test_a_role_naming_the_file_refuses_its_lowering_until_it_no_longer_names_it(
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    lower: Callable[[], Awaitable[Any]],
    act: str,
    left: list[str] | None,
) -> None:
    configurations.roles = [{"name": "viewer", "condition": _condition(NAMED)}]
    with pytest.raises(ConflictError) as refused:
        await lower()
    assert str(refused.value) == _held(act, f"- role 'viewer' names '{NAMED}' at condition")
    assert files.records[NAMED].shared_with == "*"

    configurations.roles = [{"name": "viewer", "condition": _condition("x/other")}]
    await lower()
    assert files.records[NAMED].shared_with == left


@_LOWERING
@pytest.mark.usefixtures("admin")
async def test_a_principal_naming_the_file_refuses_its_lowering_until_it_no_longer_names_it(
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    lower: Callable[[], Awaitable[Any]],
    act: str,
    left: list[str] | None,
) -> None:
    configurations.policies = [("alice", {"condition": _condition(NAMED), "policy_data": {}})]
    with pytest.raises(ConflictError) as refused:
        await lower()
    assert str(refused.value) == _held(act, f"- principal 'alice' names '{NAMED}' at condition")
    assert files.records[NAMED].shared_with == "*"

    configurations.policies = []
    await lower()
    assert files.records[NAMED].shared_with == left


@pytest.mark.usefixtures("admin")
async def test_every_configuration_naming_the_file_is_named_in_one_refusal_in_referee_order(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    _name(monkeypatch, NAMED)
    configurations.roles = [{"name": "viewer", "condition": _condition(NAMED)}]
    configurations.policies = [("alice", {"condition": _condition(NAMED), "policy_data": {}})]
    with pytest.raises(ConflictError) as refused:
        await storage_ops.unshare_resource(NAMED)
    assert str(refused.value) == _held(
        "unshared",
        f"- principal 'alice' names '{NAMED}' at condition",
        f"- role 'viewer' names '{NAMED}' at condition",
        _setting_line(),
    )


@pytest.mark.usefixtures("admin")
async def test_a_setting_the_hosting_layer_set_naming_the_file_holds_it_the_same(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    _name(monkeypatch, NAMED)
    recapture_deployment_env()
    with pytest.raises(ConflictError) as refused:
        await storage_ops.unshare_resource(NAMED)
    assert str(refused.value) == _held("unshared", _setting_line())
    assert files.records[NAMED].shared_with == "*"


@pytest.mark.usefixtures("admin")
async def test_a_key_s_policy_naming_the_file_holds_nothing(
    files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    minted = {"condition": _condition(NAMED), "policy_data": {KEY_FINGERPRINT_CLAIM: "fp"}}
    configurations.policies = [("key-1", minted)]
    await storage_ops.unshare_resource(NAMED)
    assert files.records[NAMED].shared_with is None


async def _hook_names_the_files(ids: frozenset[str]) -> list[ReferenceHolder]:
    return [
        holder_kinds.HOOK.holder(
            name="h", locator={"template": held, "site": "condition"}, summary=f"hook 'h' names {held!r}"
        )
        for held in sorted(ids)
    ]


@pytest.mark.usefixtures("admin")
async def test_a_hook_naming_the_file_holds_its_delete_and_never_its_sharing(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    held_records_shared_with_everyone(monkeypatch)
    fresh_referees(monkeypatch).register(_hook_names_the_files)
    await storage_ops.share_resource(NAMED, ["bob"])
    await storage_ops.unshare_resource(NAMED)
    assert files.records[NAMED].shared_with is None
    with pytest.raises(ConflictError, match=f"held by:\n- hook 'h' names '{NAMED}'\nremove those references first$"):
        await storage_ops.delete_resource(NAMED)


@pytest.mark.usefixtures("admin")
async def test_a_share_with_everyone_of_a_named_file_is_answered_as_it_stands(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    _name(monkeypatch, NAMED)
    shared = await storage_ops.share_resource(NAMED, "*")
    assert shared.shared_with == "*"
    assert files.records[NAMED].shared_with == "*"


@pytest.mark.usefixtures("admin")
async def test_the_holders_are_read_while_the_file_s_record_is_held(
    files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    await storage_ops.unshare_resource(NAMED)
    await storage_ops.share_resource(NAMED, "*")
    await _upload("v2")
    assert configurations.reads_held == [True, True]


@pytest.mark.usefixtures("admin")
async def test_a_holder_read_that_fails_refuses_the_unshare_with_its_error_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    async def _fails() -> list[dict[str, Any]]:
        raise RuntimeError("role store read failed")

    monkeypatch.setattr(configurations, "list_roles", _fails)
    with pytest.raises(RuntimeError, match=r"^role store read failed$"):
        await storage_ops.unshare_resource(NAMED)
    assert files.records[NAMED].shared_with == "*"


@pytest.mark.usefixtures("admin")
async def test_an_unshare_cancelled_while_it_reads_the_holders_writes_nothing_and_releases_the_record(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    reading = asyncio.Event()

    async def _never_answers() -> list[dict[str, Any]]:
        reading.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(configurations, "list_roles", _never_answers)
    unshare = asyncio.ensure_future(storage_ops.unshare_resource(NAMED))
    await asyncio.wait_for(reading.wait(), timeout=10)
    unshare.cancel()
    with pytest.raises(asyncio.CancelledError):
        await unshare
    assert files.records[NAMED].shared_with == "*"
    assert not files._locks[NAMED].locked()


# -- the edit -----------------------------------------------------------------------------------


_EDIT_DOORS = pytest.mark.parametrize("edit", [_upload, _upload_template], ids=["storage", "template"])


@_EDIT_DOORS
@pytest.mark.usefixtures("admin")
async def test_a_setting_naming_the_file_refuses_its_edit_until_its_value_no_longer_names_it(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    edit: Callable[[str], Awaitable[Any]],
) -> None:
    _name(monkeypatch, NAMED)
    record = files.records[NAMED]
    with pytest.raises(ConflictError) as refused:
        await edit("v2")
    assert str(refused.value) == _held("edited", _setting_line())
    assert await _object() == "v1"
    assert files.records[NAMED] == record

    monkeypatch.delenv(PROMPT_ENV)
    await edit("v2")
    assert await _object() == "v2"
    assert files.records[NAMED] == record


# -- a file not shared with everyone ------------------------------------------------------------


@pytest.mark.usefixtures("admin")
async def test_a_setting_naming_a_private_file_holds_its_edit_and_sharing_not_at_all_and_its_delete_still(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    _name(monkeypatch, PRIVATE)
    recapture_deployment_env()
    registry = fresh_referees(monkeypatch)
    for referee in CONFIGURATION_REFEREES:
        registry.register(referee)

    await storage_ops.upload_resource(PRIVATE, content_text="v2")
    await storage_ops.share_resource(PRIVATE, ["bob"])
    await storage_ops.unshare_resource(PRIVATE)
    assert await _object(PRIVATE) == "v2"
    assert files.records[PRIVATE].shared_with is None
    with pytest.raises(ConflictError, match=f"held by:\n{_setting_line(PRIVATE)}\nremove those references first$"):
        await storage_ops.delete_resource(PRIVATE)
    assert PRIVATE in files.records


# -- the refusal's tail, by what the caller reads -----------------------------------------------


async def _refused_unshare(monkeypatch: pytest.MonkeyPatch, configurations: _Configurations) -> str:
    _name(monkeypatch, NAMED)
    configurations.roles = [{"name": "viewer", "condition": _condition(NAMED)}]
    with pytest.raises(ConflictError) as refused:
        await storage_ops.unshare_resource(NAMED)
    return str(refused.value)


async def test_a_caller_reading_every_configuration_reads_the_plain_tail(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    with (
        level_route("config"),
        level_route("access-control"),
        bound_caller(monkeypatch, {"config": "read", "access-control": "read"}),
    ):
        refused = await _refused_unshare(monkeypatch, configurations)
    assert refused == _held("unshared", f"- role 'viewer' names '{NAMED}' at condition", _setting_line())


async def test_a_caller_reading_some_configurations_is_told_who_clears_the_others(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    with level_route("config"), level_route("access-control"), bound_caller(monkeypatch, {"config": "read"}):
        refused = await _refused_unshare(monkeypatch, configurations)
    assert refused == _held(
        "unshared",
        "- role: 1 not readable with your role",
        _setting_line(),
        tail="change those configurations first; the others need someone with access to 'access-control'",
    )


async def test_a_caller_reading_no_configuration_is_told_whom_to_ask(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    with level_route("config"), level_route("access-control"), bound_caller(monkeypatch, {}):
        refused = await _refused_unshare(monkeypatch, configurations)
    assert refused == _held(
        "unshared",
        "- role: 1 not readable with your role",
        "- setting: 1 not readable with your role",
        tail="ask someone with access to 'access-control' and 'config' to change those configurations first",
    )


@pytest.mark.usefixtures("admin")
async def test_the_edit_s_refusal_is_rendered_as_the_unshare_s(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    _name(monkeypatch, NAMED)
    refusals = []
    for act in (lambda: _upload("v2"), lambda: storage_ops.unshare_resource(NAMED)):
        with pytest.raises(ConflictError) as refused:
            await act()
        refusals.append(str(refused.value).split(" — ", 1)[1])
    assert refusals[0] == refusals[1]


def test_the_configuration_referees_are_the_policy_role_and_setting_referees() -> None:
    assert [referee.__name__ for referee in CONFIGURATION_REFEREES] == [
        "_access_control_referee",
        "_role_referee",
        "_settings_referee",
    ]
