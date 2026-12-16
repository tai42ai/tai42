"""A session's build sources read through the one check as its own identity: the template and each file it pins."""

from __future__ import annotations

from collections.abc import Collection
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.sessions import AgentTemplate, AgentTemplateOwnership, StoredFolder

from tai42_skeleton.authz.execution import IdentityBindError
from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.sessions import template_reach
from tai42_skeleton.sessions.actor import turn_binds
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError
from tai42_skeleton.storage.ownership import StoredFileOwnership

from .._fakes.caller_identity import caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .conftest import held_session

OWNER = "p-owner"
KEY = "k-session"


class _Templates:
    """The templates' ownership records by name."""

    def __init__(self) -> None:
        self.records: dict[str, AgentTemplateOwnership] = {}

    async def ownership(self, name: str) -> AgentTemplateOwnership:
        return self.records[name]


@pytest.fixture
def templates(monkeypatch: pytest.MonkeyPatch) -> _Templates:
    store = _Templates()
    monkeypatch.setattr(template_reach, "agent_template_store", lambda: store)
    set_ownership_gate(monkeypatch, enable=True)
    return store


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> MemoryStoredFileOwnership:
    return install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch) -> dict[str, CallerIdentity]:
    """The identities the engine door's bind rebuilds, by key; a key not among them is refused, as a disabled one is."""
    identities = {OWNER: caller_identity(OWNER), KEY: caller_identity(KEY, owner=OWNER)}

    async def rebuilt(key: str, *, door: str) -> CallerIdentity:
        if key not in identities:
            raise IdentityBindError(door=door, cause="its principal is disabled")
        return identities[key]

    monkeypatch.setattr(turn_binds, "rebuild_door_identity", rebuilt)
    return identities


@pytest.fixture
def binds(bound: dict[str, CallerIdentity], monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each bind the build's read asked, as the key and the door."""
    asked: list[tuple[str, str]] = []
    rebuild = turn_binds.rebuild_door_identity

    async def recorded(key: str, *, door: str) -> CallerIdentity:
        asked.append((key, door))
        return await rebuild(key, door=door)

    monkeypatch.setattr(turn_binds, "rebuild_door_identity", recorded)
    return asked


def _template(*skill_files: str, kind_folder_files: tuple[str, ...] = ()) -> AgentTemplate:
    """A version whose one skill folder ``skills`` pins ``skill_files`` and whose one kind folder pins the others."""
    skills = [StoredFolder(name="notes", source="skills", files=list(skill_files))] if skill_files else []
    kind_folders = (
        [StoredFolder(name="docs", source="docs", files=list(kind_folder_files))] if kind_folder_files else []
    )
    return AgentTemplate(
        name="assistant",
        version=1,
        kind="scripted",
        instructions="be brief",
        skills=skills,
        kind_folders=kind_folders,
    )


def _held(owner: str = OWNER, key: str | None = None) -> Any:
    return held_session(cast(Any, None), session_id="s-1", record=SimpleNamespace(owner=owner, key=key))


async def test_the_owner_s_enabled_template_and_each_file_its_folders_pin_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/notes.md", OWNER)
    files.own("docs/a.md", OWNER)

    await check_build_sources(_held(), _template("skills/notes.md", kind_folder_files=("docs/a.md",)))


@pytest.fixture
def file_reads(files: MemoryStoredFileOwnership, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Each read of the stored files' records, as the store's method and the ids it was asked."""
    reads: list[tuple[str, list[str]]] = []
    read_one = files.get

    async def get(resource_id: str) -> StoredFileOwnership | None:
        reads.append(("get", [resource_id]))
        return await read_one(resource_id)

    async def get_many(resource_ids: Collection[str]) -> dict[str, StoredFileOwnership]:
        reads.append(("get_many", list(resource_ids)))
        found = {resource_id: await read_one(resource_id) for resource_id in resource_ids}
        return {resource_id: record for resource_id, record in found.items() if record is not None}

    monkeypatch.setattr(files, "get", get)
    monkeypatch.setattr(files, "get_many", get_many)
    return reads


async def test_every_file_a_version_s_folders_pin_is_read_in_one_store_read(
    templates: _Templates,
    files: MemoryStoredFileOwnership,
    bound: dict[str, CallerIdentity],
    file_reads: list[tuple[str, list[str]]],
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    for resource_id in ("skills/a.md", "skills/b.md", "docs/a.md"):
        files.own(resource_id, OWNER)

    await check_build_sources(_held(), _template("skills/a.md", "skills/b.md", kind_folder_files=("docs/a.md",)))

    assert file_reads == [("get_many", ["skills/a.md", "skills/b.md", "docs/a.md"])]


async def test_a_version_holding_no_folder_reads_no_stored_file(
    templates: _Templates, bound: dict[str, CallerIdentity], file_reads: list[tuple[str, list[str]]]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)

    await check_build_sources(_held(), _template())

    assert file_reads == []


async def test_a_kind_folder_s_pinned_file_disabled_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/notes.md", OWNER)
    files.own("docs/off.md", OWNER, enabled=False)

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(), _template("skills/notes.md", kind_folder_files=("docs/off.md",)))

    assert (refused.value.code, refused.value.message) == ("build_refused", "file docs/off.md is disabled")


async def test_a_version_holding_a_folder_with_no_pinned_files_fails_naming_the_version_and_the_folder(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    unpinned = _template().model_copy(update={"kind_folders": [StoredFolder(name="docs", source="docs")]})

    with pytest.raises(RuntimeError, match=r"^agent assistant version 1: kind folder docs has no pinned files$"):
        await check_build_sources(_held(), unpinned)


async def test_a_skill_folder_s_pinned_file_disabled_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/notes.md", OWNER)
    files.own("skills/off.md", OWNER, enabled=False)

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(), _template("skills/notes.md", "skills/off.md"))

    assert (refused.value.code, refused.value.message) == ("build_refused", "file skills/off.md is disabled")


async def test_a_disabled_template_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER, enabled=False)

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(), _template())

    assert (refused.value.code, refused.value.message) == ("build_refused", "agent assistant is disabled")


async def test_a_pinned_file_no_longer_the_owner_s_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/theirs.md", "p-other")

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(), _template("skills/theirs.md"))

    assert (refused.value.code, refused.value.message) == (
        "build_refused",
        "file skills/theirs.md is not yours or does not exist",
    )


async def test_a_pinned_file_gone_since_the_save_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/notes.md", OWNER)

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(), _template("skills/notes.md", kind_folder_files=("docs/gone.md",)))

    assert (refused.value.code, refused.value.message) == (
        "build_refused",
        "file docs/gone.md is not yours or does not exist",
    )


async def test_a_session_with_no_key_reads_its_sources_as_its_owner_bound_at_the_engine_door(
    templates: _Templates, binds: list[tuple[str, str]]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)

    await check_build_sources(_held(), _template())

    assert binds == [(OWNER, "engine")]


async def test_a_session_with_a_key_reads_its_sources_as_its_key_bound_at_the_engine_door(
    templates: _Templates, binds: list[tuple[str, str]]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)

    await check_build_sources(_held(key=KEY), _template())

    assert binds == [(KEY, "engine")]


async def test_a_session_s_key_that_cannot_be_bound_refuses_the_build_with_the_engine_door_s_text(
    templates: _Templates, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)

    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held(key="k-disabled"), _template())

    assert (refused.value.code, refused.value.message) == (
        "build_refused",
        "the engine door's identity cannot be bound: its principal is disabled",
    )


async def test_an_owner_that_cannot_be_bound_refuses_the_build_with_the_engine_door_s_text(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held("p-ended"), _template())

    assert (refused.value.code, refused.value.message) == (
        "build_refused",
        "the engine door's identity cannot be bound: its principal is disabled",
    )
