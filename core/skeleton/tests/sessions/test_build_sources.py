"""A session's build sources read through the one check as its owner: the template and each file its folders pin."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.sessions import AgentTemplate, AgentTemplateOwnership, StoredFolder

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.sessions import template_reach
from tai42_skeleton.sessions.actor import build_sources
from tai42_skeleton.sessions.actor.build_sources import check_build_sources
from tai42_skeleton.sessions.actor.compute import StepFailedError

from .._fakes.caller_identity import caller_identity
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from .conftest import held_session

OWNER = "p-owner"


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
    """The identities the owner rebuilds to, by owner; an owner not among them cannot be bound."""
    identities = {OWNER: caller_identity(OWNER)}

    async def rebuilt(owner: str) -> CallerIdentity | None:
        return identities.get(owner)

    monkeypatch.setattr(build_sources, "rebuild_execution_identity", rebuilt)
    return identities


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


def _held(owner: str = OWNER) -> Any:
    return held_session(cast(Any, None), session_id="s-1", record=SimpleNamespace(owner=owner))


async def test_the_owner_s_enabled_template_and_each_file_its_folders_pin_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    templates.records["assistant"] = AgentTemplateOwnership(owner=OWNER)
    files.own("skills/notes.md", OWNER)
    files.own("docs/a.md", OWNER)

    await check_build_sources(_held(), _template("skills/notes.md", kind_folder_files=("docs/a.md",)))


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


async def test_an_owner_that_cannot_be_bound_refuses_the_build(
    templates: _Templates, files: MemoryStoredFileOwnership, bound: dict[str, CallerIdentity]
) -> None:
    with pytest.raises(StepFailedError) as refused:
        await check_build_sources(_held("p-ended"), _template())

    assert (refused.value.code, refused.value.message) == (
        "build_refused",
        "the owner p-ended of session s-1 cannot be bound",
    )
