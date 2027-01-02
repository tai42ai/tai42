"""A deployment-wide configuration naming a stored file shared with everyone holds the file as it is.

While a setting, a role or a principal's policy names a file shared with ``*``, its owner's edit,
unshare and share with named principals are refused ``409`` with the configurations naming it,
read on the file's record as the act holds it; the act is admitted once none names it. A file
not shared with ``*`` is held by nothing, whatever names it; a key's policy, a preset and a hook
hold no file's sharing. A file's delete reads its holders while it holds the record, so a delete
and a configuration's write naming the file, raced, end with the second refused by the first.
With access control off the configurations hold the file the same.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.access_control import KEY_FINGERPRINT_CLAIM
from tai42_contract.app import tai42_app
from tai42_contract.tools import ReferenceHolder, TemplateRef
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

import tai42_skeleton.access_control.roles as roles_module
import tai42_skeleton.access_control.store as ac_store_module
from tai42_skeleton.access_control.management import hold_principal_condition_files
from tai42_skeleton.access_control.role_apply import hold_role_condition_files
from tai42_skeleton.app import instance, template_delete_referees
from tai42_skeleton.app.build import build_app
from tai42_skeleton.app.template_delete_referees import CONFIGURATION_REFEREES
from tai42_skeleton.operations import storage as storage_ops
from tai42_skeleton.operations import templates as templates_ops
from tai42_skeleton.operations.errors import ConflictError, OperationFailedError
from tai42_skeleton.storage.everyone_shared import hold_files_shared_with_everyone
from tai42_skeleton.tools import holder_kinds

from .._deployment_env import recapture_deployment_env
from .._deployment_settings import turn_default_database_on
from .._fakes.bus import FakeBus
from .._fakes.caller_reach import CALLER, bound_caller, level_route
from .._fakes.configuration_race import Pause
from .._fakes.gated_stored_files import stage_gated_stored_files, stage_stored_file
from .._fakes.hanging_call import hang_signalling
from .._fakes.owner_share import record_share_and_publish
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_agents import serve_stored_agents
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership
from .._fakes.template_holders import fresh_referees, held_records_shared_with_everyone
from .._fakes.templated_setting import PROMPT_ENV, prompted_settings_registered
from ..access_control.conftest import FakeAccessControlPg, install_access_control_pg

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
    with tai42_app.bound(build_app()):
        records = stage_gated_stored_files(monkeypatch)
        stage_stored_file(records, NAMED, "v1", owner=CALLER, visibility="shared", shared_with="*")
        stage_stored_file(records, PRIVATE, "v1", owner=CALLER)
        yield records


@pytest.fixture
def configurations(monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership) -> Iterator[_Configurations]:
    with prompted_settings_registered():
        configured = _Configurations(files)
        monkeypatch.setattr(template_delete_referees, "_skeleton_store_configured", lambda: True)
        monkeypatch.setattr(roles_module, "role_store", lambda: configured)
        monkeypatch.setattr(ac_store_module, "access_control_store", lambda: configured)
        serve_stored_agents(monkeypatch, {})
        yield configured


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


@_LOWERING
@pytest.mark.usefixtures("admin")
async def test_a_principal_whose_inline_condition_includes_the_file_refuses_its_lowering_until_it_no_longer_does(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    lower: Callable[[], Awaitable[Any]],
    act: str,
    left: list[str] | None,
) -> None:
    monkeypatch.setattr(ac_store_module, "access_control_store", ac_store_module.PostgresAccessControlStore)
    turn_default_database_on(monkeypatch)
    pg = install_access_control_pg(monkeypatch, FakeAccessControlPg())
    condition = {"id": None, "content": f"{{% include '{NAMED}' %}}", "kwargs": {}}
    pg.add_policy("alice", scopes=["*"], condition=condition)
    pg.add_policy("bob", scopes=["*"])
    with pytest.raises(ConflictError) as refused:
        await lower()
    assert str(refused.value) == _held(act, f"- principal 'alice' names '{NAMED}' at condition")
    assert files.records[NAMED].shared_with == "*"

    pg.policies.clear()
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


def _included_by(files: MemoryStoredFileOwnership, *texts: str) -> None:
    """Stage each of ``texts`` shared with everyone: the last one includes the named file, each other the next one."""
    for text, included in zip(texts, (*texts[1:], NAMED), strict=True):
        body = f"{{% include '{included}' %}}"
        stage_stored_file(files, text, body, owner=CALLER, visibility="shared", shared_with="*")


@pytest.mark.parametrize("texts", [("x/root",), ("x/root", "x/part")], ids=["directly", "through another"])
@pytest.mark.parametrize(
    ("act", "verb"),
    [
        (lambda: storage_ops.unshare_resource(NAMED), "unshared"),
        (lambda: storage_ops.share_resource(NAMED, ["bob"]), "shared with named principals"),
        (lambda: _upload("v2"), "edited"),
    ],
    ids=["unshare", "share-with-named", "edit"],
)
@pytest.mark.usefixtures("admin")
async def test_every_configuration_naming_a_text_that_includes_the_file_holds_it_until_none_does(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    texts: tuple[str, ...],
    act: Callable[[], Awaitable[Any]],
    verb: str,
) -> None:
    _included_by(files, *texts)
    _name(monkeypatch, "x/root")
    configurations.roles = [{"name": "viewer", "condition": _condition(NAMED)}]
    configurations.policies = [("alice", {"condition": _condition("x/root"), "policy_data": {}})]
    with pytest.raises(ConflictError) as refused:
        await act()
    assert str(refused.value) == _held(
        verb,
        "- principal 'alice' names 'x/root' at condition",
        f"- role 'viewer' names '{NAMED}' at condition",
        _setting_line("x/root"),
    )
    assert files.records[NAMED].shared_with == "*"
    assert await _object() == "v1"

    monkeypatch.delenv(PROMPT_ENV)
    configurations.roles = []
    configurations.policies = [("alice", {"condition": _condition(PRIVATE), "policy_data": {}})]
    await act()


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


async def _hook_names_the_file() -> dict[str, list[ReferenceHolder]]:
    return {
        NAMED: [
            holder_kinds.HOOK.holder(
                name="h", locator={"template": NAMED, "site": "condition"}, summary=f"hook 'h' names {NAMED!r}"
            )
        ]
    }


@pytest.mark.usefixtures("admin")
async def test_a_hook_naming_the_file_holds_its_delete_and_never_its_sharing(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations
) -> None:
    held_records_shared_with_everyone(monkeypatch)
    fresh_referees(monkeypatch).register(_hook_names_the_file)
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

    monkeypatch.setattr(configurations, "list_roles", hang_signalling(reading))
    unshare = asyncio.ensure_future(storage_ops.unshare_resource(NAMED))
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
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


# -- a delete racing a configuration's write naming the file ------------------------------------


_DELETE_DOORS = pytest.mark.parametrize(
    ("delete", "head"),
    [
        (lambda: storage_ops.delete_resource(NAMED), f"file {NAMED} cannot be deleted"),
        (lambda: templates_ops.delete_template(NAMED), f"file {NAMED} cannot be deleted"),
        (lambda: storage_ops.delete_dir("x"), "directory 'x' cannot be deleted"),
    ],
    ids=["storage", "template", "directory"],
)


@dataclass
class _ConfigurationWrite:
    """A configuration's write naming :data:`NAMED`: its hold, the store write it lands, and its holder line."""

    hold: Callable[[], AbstractAsyncContextManager[None]]
    land: Callable[[], None]
    line: str


def _configuration_write(
    kind: str, monkeypatch: pytest.MonkeyPatch, configurations: _Configurations
) -> _ConfigurationWrite:
    def land_role() -> None:
        configurations.roles = [{"name": "viewer", "condition": _condition(NAMED)}]

    def land_principal() -> None:
        configurations.policies = [("alice", {"condition": _condition(NAMED), "policy_data": {}})]

    if kind == "role":
        return _ConfigurationWrite(
            lambda: hold_role_condition_files("viewer", _condition(NAMED), ValueError),
            land_role,
            f"- role 'viewer' names '{NAMED}' at condition",
        )
    if kind == "principal":
        return _ConfigurationWrite(
            lambda: hold_principal_condition_files("alice", _condition(NAMED)),
            land_principal,
            f"- principal 'alice' names '{NAMED}' at condition",
        )
    return _ConfigurationWrite(
        lambda: hold_files_shared_with_everyone(
            [(f"setting {PROMPT_ENV}", [TemplateRef(id=NAMED, site="prompt")])], ValueError
        ),
        lambda: _name(monkeypatch, NAMED),
        _setting_line(),
    )


_CONFIGURATION_KINDS = pytest.mark.parametrize("kind", ["role", "principal", "setting"])
_GATE = pytest.mark.parametrize("gate", [True, False], ids=["gate-on", "gate-off"])


@pytest.fixture
def delete_referees(monkeypatch: pytest.MonkeyPatch, configurations: _Configurations) -> None:
    registry = fresh_referees(monkeypatch)
    for referee in CONFIGURATION_REFEREES:
        registry.register(referee)


@_DELETE_DOORS
@_CONFIGURATION_KINDS
@_GATE
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_delete_racing_a_configuration_write_naming_the_file_waits_and_is_refused_by_it(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
    kind: str,
    gate: bool,
) -> None:
    set_ownership_gate(monkeypatch, enable=gate)
    write = _configuration_write(kind, monkeypatch, configurations)
    async with write.hold():
        deleting = asyncio.ensure_future(delete())
        await poll_until(lambda: files.waiting[NAMED] == 1)
        assert not deleting.done()
        write.land()
    (outcome,) = await asyncio.gather(deleting, return_exceptions=True)
    assert isinstance(outcome, ConflictError)
    assert str(outcome) == f"{head} — held by:\n{write.line}\nremove those references first"
    assert NAMED in files.records
    assert await _object() == "v1"
    assert not files._locks[NAMED].locked()


@_DELETE_DOORS
@_CONFIGURATION_KINDS
@_GATE
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_configuration_write_racing_the_delete_of_the_file_it_names_waits_and_is_refused_by_its_absence(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
    kind: str,
    gate: bool,
) -> None:
    set_ownership_gate(monkeypatch, enable=gate)
    write = _configuration_write(kind, monkeypatch, configurations)
    provider = instance.app.storage.provider
    assert provider is not None
    pause = Pause()
    provider_delete = provider.delete

    async def paused_delete(path: str) -> None:
        await pause()
        await provider_delete(path)

    monkeypatch.setattr(provider, "delete", paused_delete)

    async def configuration_write() -> None:
        async with write.hold():
            write.land()

    deleting = asyncio.ensure_future(delete())
    await asyncio.wait_for(pause.reached.wait(), timeout=WAIT_TIMEOUT_S)
    writing = asyncio.ensure_future(configuration_write())
    await poll_until(lambda: files.waiting[NAMED] == 1)
    assert not writing.done()
    pause.release()
    await deleting
    (outcome,) = await asyncio.gather(writing, return_exceptions=True)
    assert isinstance(outcome, ValueError)
    assert (
        str(outcome)
        == f"stored id '{NAMED}' at {'prompt' if kind == 'setting' else 'condition'} is not a stored template"
    )
    assert NAMED not in files.records


@_DELETE_DOORS
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_delete_reads_the_holders_while_the_file_s_record_is_held(
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
) -> None:
    await delete()
    assert configurations.reads_held == [True]
    assert NAMED not in files.records


@_DELETE_DOORS
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_holder_read_that_fails_inside_the_delete_s_standing_deletes_nothing_and_releases_the_record(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
) -> None:
    async def _fails() -> list[dict[str, Any]]:
        assert files._locks[NAMED].locked()
        raise RuntimeError("role store read failed")

    monkeypatch.setattr(configurations, "list_roles", _fails)
    with pytest.raises(OperationFailedError, match=f"^{head}: a holder could not be read \\(RuntimeError\\)$"):
        await delete()
    assert NAMED in files.records
    assert await _object() == "v1"
    assert not files._locks[NAMED].locked()


@_DELETE_DOORS
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_referee_s_own_error_inside_the_delete_s_standing_propagates_and_deletes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
) -> None:
    refused = ConflictError("the role store refused the read")

    async def _refuses() -> list[dict[str, Any]]:
        assert files._locks[NAMED].locked()
        raise refused

    monkeypatch.setattr(configurations, "list_roles", _refuses)
    with pytest.raises(ConflictError) as caught:
        await delete()
    assert caught.value is refused
    assert NAMED in files.records
    assert await _object() == "v1"
    assert not files._locks[NAMED].locked()


@_DELETE_DOORS
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_a_delete_cancelled_while_it_reads_the_holders_deletes_nothing_and_releases_the_record(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
) -> None:
    reading = asyncio.Event()

    monkeypatch.setattr(configurations, "list_roles", hang_signalling(reading))
    deleting = asyncio.ensure_future(delete())
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
    deleting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deleting
    assert NAMED in files.records
    assert await _object() == "v1"
    assert not files._locks[NAMED].locked()


# -- with access control off ---------------------------------------------------------------------


def _configure(kind: str, monkeypatch: pytest.MonkeyPatch, configurations: _Configurations, resource_id: str) -> str:
    """Make a ``kind`` configuration name ``resource_id``; answer its holder line."""
    if kind == "setting":
        _name(monkeypatch, resource_id)
        return _setting_line(resource_id)
    if kind == "role":
        configurations.roles = [{"name": "viewer", "condition": _condition(resource_id)}]
        return f"- role 'viewer' names '{resource_id}' at condition"
    configurations.policies = [("alice", {"condition": _condition(resource_id), "policy_data": {}})]
    return f"- principal 'alice' names '{resource_id}' at condition"


def _unconfigure(kind: str, monkeypatch: pytest.MonkeyPatch, configurations: _Configurations) -> None:
    if kind == "setting":
        monkeypatch.delenv(PROMPT_ENV)
    configurations.roles = []
    configurations.policies = []


_HELD_ACTS = pytest.mark.parametrize(
    ("act", "verb", "landed"),
    [
        (lambda: _upload("v2"), "edited", "edit"),
        (lambda: _upload_template("v2"), "edited", "edit"),
        (lambda: storage_ops.unshare_resource(NAMED), "unshared", None),
        (lambda: storage_ops.share_resource(NAMED, ["bob"]), "shared with named principals", ["bob"]),
    ],
    ids=["storage-edit", "template-edit", "unshare", "share-with-named"],
)


@_HELD_ACTS
@_CONFIGURATION_KINDS
@pytest.mark.usefixtures("admin")
async def test_with_access_control_off_a_configuration_naming_the_file_holds_it_until_it_no_longer_names_it(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    act: Callable[[], Awaitable[Any]],
    verb: str,
    landed: str | list[str] | None,
    kind: str,
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    line = _configure(kind, monkeypatch, configurations, NAMED)
    record = files.records[NAMED]
    with pytest.raises(ConflictError) as refused:
        await act()
    assert str(refused.value) == _held(verb, line)
    assert files.records[NAMED] == record
    assert await _object() == "v1"

    _unconfigure(kind, monkeypatch, configurations)
    await act()
    if landed == "edit":
        assert await _object() == "v2"
        assert files.records[NAMED] == record
    else:
        assert files.records[NAMED].shared_with == landed


@_CONFIGURATION_KINDS
@pytest.mark.usefixtures("admin")
async def test_with_access_control_off_a_configuration_naming_a_private_file_holds_its_edit_and_sharing_not_at_all(
    monkeypatch: pytest.MonkeyPatch, files: MemoryStoredFileOwnership, configurations: _Configurations, kind: str
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    _configure(kind, monkeypatch, configurations, PRIVATE)

    await storage_ops.upload_resource(PRIVATE, content_text="v2")
    await storage_ops.share_resource(PRIVATE, ["bob"])
    await storage_ops.unshare_resource(PRIVATE)

    assert await _object(PRIVATE) == "v2"
    assert files.records[PRIVATE].shared_with is None


@_DELETE_DOORS
@_CONFIGURATION_KINDS
@pytest.mark.usefixtures("admin", "delete_referees")
async def test_with_access_control_off_a_configuration_naming_the_file_refuses_its_delete(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    delete: Callable[[], Awaitable[Any]],
    head: str,
    kind: str,
) -> None:
    set_ownership_gate(monkeypatch, enable=False)
    line = _configure(kind, monkeypatch, configurations, NAMED)
    with pytest.raises(ConflictError) as refused:
        await delete()
    assert str(refused.value) == f"{head} — held by:\n{line}\nremove those references first"
    assert NAMED in files.records
    assert await _object() == "v1"


# -- the edit's exits while it reads the holders -------------------------------------------------


def _share_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    bus = instance.app._bus
    assert isinstance(bus, FakeBus)
    return record_share_and_publish(monkeypatch, bus)


@_EDIT_DOORS
@pytest.mark.usefixtures("admin")
async def test_a_holder_read_that_fails_refuses_the_edit_with_its_error_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    edit: Callable[[str], Awaitable[Any]],
) -> None:
    async def _fails() -> list[dict[str, Any]]:
        raise RuntimeError("role store read failed")

    monkeypatch.setattr(configurations, "list_roles", _fails)
    events = _share_events(monkeypatch)
    record = files.records[NAMED]
    with pytest.raises(RuntimeError, match=r"^role store read failed$"):
        await edit("v2")
    assert await _object() == "v1"
    assert files.records[NAMED] == record
    assert not files._locks[NAMED].locked()
    assert events == ["share held", "share released"]


@_EDIT_DOORS
@pytest.mark.usefixtures("admin")
async def test_an_edit_cancelled_while_it_reads_the_holders_writes_nothing_and_releases_the_record(
    monkeypatch: pytest.MonkeyPatch,
    files: MemoryStoredFileOwnership,
    configurations: _Configurations,
    edit: Callable[[str], Awaitable[Any]],
) -> None:
    reading = asyncio.Event()

    monkeypatch.setattr(configurations, "list_roles", hang_signalling(reading))
    events = _share_events(monkeypatch)
    record = files.records[NAMED]
    editing = asyncio.ensure_future(edit("v2"))
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
    editing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await editing
    assert await _object() == "v1"
    assert files.records[NAMED] == record
    assert not files._locks[NAMED].locked()
    assert events == ["share held", "share released"]
