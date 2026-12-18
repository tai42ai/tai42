"""The schema changes that migrate a state's stored records, over the booted stack's HTTP doors."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.stack import TaiStack


def _declaration(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": {"type": "object", "properties": properties, "additionalProperties": False},
        "subject_kinds": ["thread", "case"],
        "default_subject_kind": "thread",
    }


@pytest.mark.needs("kind:states")
async def test_a_migrating_re_declare_rewrites_every_record_and_a_misfit_changes_nothing(
    core_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = core_stack.api()
    state = uniq("notes")
    path = f"/api/states/{state}"
    thread = f"{path}/records/agent/relay/thread/t1"
    case = f"{path}/records/agent/relay/case/c1"
    old = _declaration({"text": {"type": "string"}, "rank": {"type": "string"}})
    new = _declaration({"note": {"type": "string"}, "rank": {"type": "integer"}})
    program = (
        'if $subject.kind == "case" then {note: ("case " + .text)} else {note: .text} end + {rank: (.rank | tonumber)}'
    )

    created = await api.put(path, json={"declaration": old})
    assert created["migrated"] is None
    await api.put(thread, json={"text": "one", "rank": "1"})
    await api.put(case, json={"text": "two", "rank": "2"})

    # The narrowing is refused without a migration, and accepted with one.
    refused = await api.put(path, json={"declaration": new}, expect=409)
    assert refused["code"] == "state-schema-narrows"
    saved = await api.put(path, json={"declaration": new, "migration": {"program": program}})
    assert saved["migrated"] == 2
    assert saved["version"] > created["version"]
    assert (await api.get(thread))["data"] == {"note": "one", "rank": 1}
    assert (await api.get(case))["data"] == {"note": "case two", "rank": 2}
    assert len((await api.get(f"{thread}/writes"))["items"]) == 2
    history = await api.get(f"{path}/migrations")
    assert [(m["from_version"], m["to_version"], m["records"], m["program"]) for m in history] == [
        (created["version"], saved["version"], 2, program)
    ]

    # One record the program leaves outside the new schema fails the whole re-declare.
    failed = await api.put(
        path,
        json={
            "declaration": _declaration({"note": {"type": "string"}, "rank": {"type": "string"}}),
            "migration": {"program": 'if $subject.kind == "case" then . else .rank |= tostring end'},
        },
        expect=409,
    )
    assert failed["code"] == "state-migration-failed"
    assert failed["subject"] == {"target_kind": "agent", "target_name": "relay", "kind": "case", "key": "c1"}
    assert (await api.get(thread))["data"] == {"note": "one", "rank": 1}
    assert (await api.get(path))["schema"] == new["schema"]
    assert await api.get(f"{path}/migrations") == history

    # A writer is held to the new shape.
    await api.put(thread, json={"text": "old", "rank": "3"}, expect=422)


def _ranked_template(name: str, field: str = "rank") -> dict[str, Any]:
    """The install body of a template whose fragment requires the integer ``field``."""
    return {
        "document": {
            "kind": "state-template",
            "name": name,
            "parameters": {"factor": {"schema": {"type": "integer"}, "default": 10}},
            "schema": {"type": "object", "properties": {field: {"type": "integer"}}, "required": [field]},
        }
    }


@pytest.mark.needs("kind:states")
async def test_an_attach_and_a_detach_migrate_the_records_they_would_strand(
    core_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = core_stack.api()
    state = uniq("notes")
    template = uniq("ranked").replace("_", "-")
    path = f"/api/states/{state}"
    record = f"{path}/records/agent/relay/thread/t1"
    attachment = f"{path}/attachments/{template}"
    await api.put(path, json={"declaration": _declaration({"text": {"type": "string"}})})
    await api.put(record, json={"text": "one"})
    await api.put(f"/api/state-templates/{template}", json=_ranked_template(template))

    refused = await api.put(attachment, json={"path": []}, expect=409)
    assert (refused["code"], refused["state"], refused["template"], refused["path"]) == (
        "state-schema-narrows",
        state,
        template,
        [],
    )
    assert refused["reasons"]
    attached = await api.put(attachment, json={"path": [], "migration": {"program": ".rank = 1"}})
    assert attached["migrated"] == 1
    assert (await api.get(record))["data"] == {"text": "one", "rank": 1}

    assert (await api.delete(attachment, expect=409))["code"] == "state-schema-narrows"
    detached = await api.delete(attachment, json={"migration": {"program": "{text: (.text + (.rank | tostring))}"}})
    assert detached["migrated"] == 1
    assert detached["version"] > attached["version"]
    assert (await api.get(record))["data"] == {"text": "one1"}
    assert [(m["template"], m["path"], m["records"]) for m in await api.get(f"{path}/migrations")] == [
        (template, [], 1),
        (template, [], 1),
    ]
    await api.delete(f"/api/state-templates/{template}")


@pytest.mark.needs("kind:states")
async def test_a_template_replace_migrates_every_attached_state_or_none(
    core_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = core_stack.api()
    states = sorted((uniq("notes"), uniq("events")))
    template = uniq("ranked").replace("_", "-")
    install = f"/api/state-templates/{template}"
    await api.put(install, json=_ranked_template(template))
    for rank, state in enumerate(states, start=1):
        await api.put(f"/api/states/{state}", json={"declaration": _declaration({"text": {"type": "string"}})})
        await api.put(f"/api/states/{state}/attachments/{template}", json={"path": ["box"]})
        await api.put(f"/api/states/{state}/records/agent/relay/thread/t1", json={"text": "one", "box": {"rank": rank}})
    replace = f"{install}?replace=true"
    scored = _ranked_template(template, "score")

    assert (await api.put(replace, json=scored, expect=409))["code"] == "state-schema-narrows"
    failing = {"program": 'if .rank == 2 then error("stop") else {score: .rank} end'}
    failed = await api.put(replace, json={**scored, "migration": failing}, expect=409)
    assert (failed["code"], failed["state"], failed["template"]) == ("state-migration-failed", states[1], template)
    first = f"/api/states/{states[0]}/records/agent/relay/thread/t1"
    assert (await api.get(first))["data"] == {"text": "one", "box": {"rank": 1}}

    program = "{score: (.rank * $parameters.factor)}"
    saved = await api.put(replace, json={**scored, "migration": {"program": program}})
    assert saved["migrated"] == 2
    for rank, state in enumerate(states, start=1):
        migrated = await api.get(f"/api/states/{state}/records/agent/relay/thread/t1")
        assert migrated["data"] == {"text": "one", "box": {"score": 10 * rank}}
        (entry,) = await api.get(f"/api/states/{state}/migrations")
        assert (entry["template"], entry["path"], entry["program"]) == (template, ["box"], program)
