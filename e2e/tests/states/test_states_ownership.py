"""A state, a state template and a jq library file are each one owned record, asked at every door that names it.

Over ``ownership_stack`` (access control on, two replicas), by members acting signed in:

- every door of a state refuses a stranger with one answer; a sharee uses the records and the programs, and the
  schema, the attachments and the sharing stay the owner's;
- a disabled state is used by nobody and read by its owner alone;
- a state under a template its owner may no longer use keeps its record reads and its owner's repairs, and refuses
  every write until it is detached;
- a program composes in the view of its template's owner: a def of a shared file runs with the private def it calls,
  which nobody else names; a def name is held by one file of the deployment;
- a transfer moves the owner alone; a stored text is read with the right of the record that holds it; an attachment
  keeps its author's parameters alone;
- the backup carries whose each is and both texts; the command line prints one row per record.

What an ownership act, a use under a shared template, a member's view and a state's holders cost is recorded on each
measuring case beside the act it is read against, as properties of the test's report; no case asserts a time. The
shipped template and the deployment's own view are read over stacks with access control off.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from subprocess import CompletedProcess
from typing import Any
from urllib.parse import quote

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.jq_library import (
    JQ_LIBRARY_FILES_PATH,
    jq_library_files,
    own_jq_library,
    put_jq_library,
    put_jq_library_file,
)
from tai42_e2e.keys import mint_owned, signed_in_member
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_text, run_tai, table_rows
from tai42_e2e.team_things import act_on_team_thing, out_of_reach
from tai42_e2e.tool_runs import await_succeeded, submit

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:accounts",
    "kind:states",
    "kind:storage",
    "mutable",
    "setting:seeded-access-control",
    "setting:router:backup",
    "topology:replicas",
    "cli",
    "files",
)

_STATES = "states"
_TEMPLATES = "state-templates"
_FILES = "jq-library-files"
_PENDING_SAVES_PATH = "/api/state-pending-saves"

_STATE_NAME_LAW = "^[a-z0-9][a-z0-9_-]*$"
_TEMPLATE_NAME_LAW = "^[a-z](?:[a-z0-9]|-(?=[a-z0-9])){0,62}$"

_NOTE_SCHEMA = {"type": "object", "properties": {"note": {"type": "string"}}}

#: The programs of a template over its ``count``: one read, one write.
_COUNT_PROGRAMS = {
    "size": {"purpose": "input", "jq": {"content": ".count // 0"}},
    "set": {
        "purpose": "update",
        "writes": [["count"]],
        "jq": {"content": '[{op: "set", path: ["count"], value: $input}]'},
    },
}

#: How many times a measured act is timed; the recorded figure is the median.
_ROUNDS = 5

type _Record = Callable[[str, object], None]


# -- helpers ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Member:
    """A member acting signed in: its principal and its client."""

    principal: str
    api: ApiClient


async def _member(stack: TaiStack, uniq: Callable[[str], str], role: str = "editor") -> _Member:
    return _Member(*await signed_in_member(stack, stack.api(), uniq, role=role))


def _declaration(schema: dict[str, Any] | None = None, *, description: str = "") -> dict[str, Any]:
    return {
        "declaration": {
            "description": description,
            "schema": _NOTE_SCHEMA if schema is None else schema,
            "subject_kinds": ["thread"],
            "default_subject_kind": "thread",
        }
    }


def _document(name: str, programs: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "kind": "state-template",
        "name": name,
        "schema": {"type": "object", "properties": {"count": {"type": "integer"}}},
        "template_jq": _COUNT_PROGRAMS if programs is None else programs,
        **fields,
    }


def _reading(jq: str) -> dict[str, Any]:
    """The programs of a template whose one program ``read`` is ``jq``."""
    return {"read": {"purpose": "input", "jq": {"content": jq}}}


def _state_path(name: str, act: str = "") -> str:
    return f"/api/states/{name}{act}"


def _template_path(name: str, act: str = "") -> str:
    return f"/api/state-templates/{name}{act}"


def _record_path(state: str, act: str = "", *, key: str = "t1") -> str:
    return f"/api/states/{state}/records/agent/a-42/thread/{key}{act}"


async def _make_state(api: ApiClient, uniq: Callable[[str], str]) -> str:
    name = uniq("state")
    await api.put(_state_path(name), json=_declaration())
    return name


def _template_name(uniq: Callable[[str], str]) -> str:
    return uniq("template").replace("_", "-")


async def _make_template(
    api: ApiClient, uniq: Callable[[str], str], programs: dict[str, Any] | None = None, **fields: Any
) -> str:
    name = _template_name(uniq)
    await api.put(_template_path(name), json={"document": _document(name, programs, **fields)})
    return name


async def _attach(api: ApiClient, state: str, template: str, **body: Any) -> dict[str, Any]:
    return await api.put(_state_path(state, f"/attachments/{template}"), json={"path": ["box"], **body})


async def _share(owner: _Member, path: str, *sharees: _Member) -> None:
    await owner.api.post(f"{path}/share", json={"with": [sharee.principal for sharee in sharees]})


async def _named(api: ApiClient, path: str) -> dict[str, dict[str, Any]]:
    """The rows the list at ``path`` serves, by name."""
    return {row["name"]: row for row in await api.get(path)}


# -- the doors -------------------------------------------------------------------------------------


type _Door = tuple[str, str, dict[str, Any] | None]


def _owner_doors(state: str, template: str, sharee: str) -> list[_Door]:
    """The acts on ``state`` its owner alone does; ``template`` is attached on it."""
    attachment = _state_path(state, f"/attachments/{template}")
    return [
        ("PUT", _state_path(state), _declaration()),
        ("DELETE", _state_path(state), None),
        ("POST", _state_path(state, "/share"), {"with": [sharee]}),
        ("POST", _state_path(state, "/unshare"), None),
        ("PUT", attachment, {"path": ["other"]}),
        ("POST", f"{attachment}/check", {"path": ["other"]}),
        ("PATCH", attachment, {"declarations": {}}),
        ("DELETE", attachment, None),
    ]


def _read_doors(state: str, template: str) -> list[_Door]:
    """The reads of ``state`` a sharee does as its owner does, asking nothing of a template."""
    return [
        ("GET", _state_path(state), None),
        ("GET", _state_path(state, "/stats"), None),
        ("GET", _state_path(state, "/migrations"), None),
        ("GET", _state_path(state, "/consumers"), None),
        ("GET", _state_path(state, "/attachments"), None),
        ("GET", _state_path(state, f"/attachments/{template}"), None),
        ("GET", _state_path(state, f"/attachments/{template}/referees"), None),
    ]


def _record_reads(state: str) -> list[_Door]:
    """The uses of ``state`` that read records alone, asking nothing of a template."""
    return [
        ("GET", _state_path(state, "/subjects"), None),
        ("POST", _state_path(state, "/records/search"), {"filters": {"note": "x"}}),
        ("GET", _record_path(state), None),
        ("GET", _record_path(state, "/writes"), None),
    ]


def _template_uses(state: str) -> list[_Door]:
    """The uses of ``state`` made through its schema or a program, which ask its attached templates too.

    In an order each is admitted in: a write before the erase and the fold that end the record."""
    into = {"target_kind": "agent", "target_name": "a-42", "kind": "thread", "key": "t2"}
    return [
        ("POST", _state_path(state, "/records/validate"), {"note": "x"}),
        ("GET", _state_path(state, "/records/check"), None),
        ("PUT", _record_path(state), {"note": "x"}),
        ("PATCH", _record_path(state), {"note": "y"}),
        ("POST", _record_path(state, "/deltas"), {"ops": [{"op": "set", "path": ["note"], "value": "z"}]}),
        ("GET", _record_path(state, "/template-jq/size"), None),
        ("POST", _record_path(state, "/template-jq/set"), {"input": 4}),
        ("DELETE", _record_path(state), None),
        ("POST", _record_path(state, "/fold"), {"into": into, "mode": "switch"}),
    ]


async def _answers(api: ApiClient, doors: Sequence[_Door]) -> dict[str, int]:
    """The status each door answers ``api``'s caller."""
    return {
        f"{method} {path}": (await api.request_raw(method, path, json=body)).status_code for method, path, body in doors
    }


async def _refused_alike(api: ApiClient, doors: Sequence[_Door], refusal: tuple[int, str]) -> None:
    """Assert that every door answers ``api``'s caller ``refusal``."""
    refused = {f"{method} {path}": await refusal_of(api, method, path, json=body) for method, path, body in doors}
    assert refused == dict.fromkeys(refused, refusal)


async def _failed_save(api: ApiClient, state: str) -> str:
    """The id of a failed pending save that writes ``state``, left by a run of ``api``'s caller."""
    run = await submit(api, "e2e_write_then_defer", {"state": state, "key": "t-held", "target": "e2e_fail"})
    await await_succeeded(api, run, deadline=60.0)

    async def failed() -> str | None:
        page = await api.get(f"{_PENDING_SAVES_PATH}?status=failed")
        return next((save["id"] for save in page["items"] if save["states"] == [state]), None)

    return await wait_for_async(failed, deadline=60.0, message=f"no failed pending save writes {state!r}")


@pytest.mark.needs("probe-tools")
async def test_every_door_of_a_state_answers_a_stranger_as_if_nothing_stood_there(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, stranger = await _member(stack, uniq), await _member(stack, uniq)
    state, template = await _make_state(owner.api, uniq), await _make_template(owner.api, uniq)
    await _attach(owner.api, state, template)
    await owner.api.put(_record_path(state), json={"note": "kept"})

    def doors(name: str) -> list[_Door]:
        return [
            *_read_doors(name, template),
            *_record_reads(name),
            *_template_uses(name),
            *_owner_doors(name, template, stranger.principal),
        ]

    for port in (stack.port_a, stack.port_b):
        api = stranger.api.at(stack.base_url(port))
        await _refused_alike(api, doors(state), (404, out_of_reach("state", state)))
        assert state not in await _named(api, "/api/states")
    # A name nobody declared answers the same, at every door but the create.
    absent = uniq("absent")
    undeclared = [door for door in doors(absent) if door[:2] != ("PUT", _state_path(absent))]
    await _refused_alike(stranger.api, undeclared, (404, out_of_reach("state", absent)))

    save = await _failed_save(owner.api, state)
    for port in (stack.port_a, stack.port_b):
        api = stranger.api.at(stack.base_url(port))
        assert (await api.get(_PENDING_SAVES_PATH))["items"] == []
        acts: list[_Door] = [
            ("POST", f"{_PENDING_SAVES_PATH}/{save}/retry", None),
            ("DELETE", f"{_PENDING_SAVES_PATH}/{save}", None),
        ]
        await _refused_alike(api, acts, (404, f"no pending save {save}"))
    assert (await owner.api.delete(f"{_PENDING_SAVES_PATH}/{save}")) == {"discarded": save}

    assert (await owner.api.get(_record_path(state)))["data"] == {"note": "kept"}
    row = (await _named(owner.api, "/api/states"))[state]
    assert (row["owner"], row["visibility"], row["shared_with"]) == (owner.principal, "private", None)


async def test_every_door_of_a_template_and_of_a_file_answers_a_stranger_as_if_nothing_stood_there(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, stranger = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    template, key = await _make_template(owner.api, uniq), f"{uniq('file')}.jq"
    text = f"def {uniq('one')}: 1;\n"
    await put_jq_library(owner.api, {key: text})
    shared = {"with": [stranger.principal]}

    template_doors: list[_Door] = [
        ("GET", _template_path(template), None),
        ("PUT", _template_path(template), {"document": _document(template)}),
        ("PUT", f"{_template_path(template)}?replace=true", {"document": _document(template)}),
        ("DELETE", _template_path(template), None),
        ("POST", _template_path(template, "/share"), shared),
        ("POST", _template_path(template, "/unshare"), None),
    ]
    await _refused_alike(stranger.api, template_doors, (404, out_of_reach("state template", template)))
    file_doors: list[_Door] = [
        ("PUT", JQ_LIBRARY_FILES_PATH, {"files": {key: f"def {uniq('theirs')}: 2;\n"}}),
        ("POST", f"{JQ_LIBRARY_FILES_PATH}/{key}/share", shared),
        ("POST", f"{JQ_LIBRARY_FILES_PATH}/{key}/unshare", None),
    ]
    await _refused_alike(stranger.api, file_doors, (404, out_of_reach("jq library file", key)))

    # Their own state attaches nothing of another's, and the check says what the attach says.
    state = await _make_state(stranger.api, uniq)
    attachment = _state_path(state, f"/attachments/{template}")
    attaching: list[_Door] = [("POST", f"{attachment}/check", {"path": []}), ("PUT", attachment, {"path": []})]
    await _refused_alike(stranger.api, attaching, (404, out_of_reach("state template", template)))
    assert template not in await _named(stranger.api, "/api/state-templates")
    assert key not in await jq_library_files(stranger.api)
    assert await own_jq_library(owner.api) == {key: text}


async def test_a_sharee_uses_a_state_under_its_owner_s_templates_and_changes_nothing_of_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    state, template = await _make_state(owner.api, uniq), await _make_template(owner.api, uniq)
    await _attach(owner.api, state, template)
    await _share(owner, _state_path(state), sharee)
    on_b = sharee.api.at(stack.base_url(stack.port_b))

    row = (await _named(on_b, "/api/states"))[state]
    assert (row["owner"], row["shared_with"], row["enabled"]) == (owner.principal, [sharee.principal], True)
    uses = [*_read_doors(state, template), *_template_uses(state), *_record_reads(state)]
    answers = await _answers(on_b, uses)
    assert answers == dict.fromkeys(answers, 200)
    await _refused_alike(on_b, _owner_doors(state, template, sharee.principal), (404, out_of_reach("state", state)))

    # The template itself is not shared: the state tells its programs, never their text.
    await on_b.post(_record_path(state, "/template-jq/set", key="t3"), json={"input": 4})
    assert (await owner.api.get(_record_path(state, "/template-jq/size", key="t3")))["value"] == 4
    (attached,) = await on_b.get(_state_path(state, "/attachments"))
    assert (attached["template"], attached["attached"]["owner"]) == (template, owner.principal)
    assert {program["name"]: program["purpose"] for program in attached["attached"]["programs"]} == {
        "size": "input",
        "set": "update",
    }
    assert ".count // 0" not in repr(attached)
    refused = await refusal_of(on_b, "GET", _template_path(template))
    assert refused == (404, out_of_reach("state template", template))

    await owner.api.post(_state_path(state, "/unshare"))
    await _refused_alike(on_b, uses, (404, out_of_reach("state", state)))
    assert state not in await _named(on_b, "/api/states")


async def test_a_disabled_state_is_used_by_nobody_and_read_by_its_owner_alone(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    admin = await _member(stack, uniq, "admin")
    state, template = await _make_state(owner.api, uniq), await _make_template(owner.api, uniq)
    await _attach(owner.api, state, template)
    await owner.api.put(_record_path(state), json={"note": "kept"})

    await act_on_team_thing(admin.api, _STATES, state, "disable")
    await _share(owner, _state_path(state), sharee)

    disabled = (409, f"state {state} is disabled")
    uses = [*_record_reads(state), *_template_uses(state)]
    await _refused_alike(owner.api, uses, disabled)
    await _refused_alike(sharee.api, [*_read_doors(state, template), *uses], disabled)
    assert state not in await _named(sharee.api, "/api/states")
    assert (await owner.api.get(_state_path(state)))["enabled"] is False
    assert (await _named(owner.api, "/api/states"))[state]["enabled"] is False

    await act_on_team_thing(admin.api, _STATES, state, "enable")
    on_b = sharee.api.at(stack.base_url(stack.port_b))
    assert (await on_b.get(_record_path(state)))["data"] == {"note": "kept"}


# -- a template its state's owner may no longer use ------------------------------------------------


async def test_a_state_under_a_template_taken_back_is_read_and_repaired_and_written_once_detached(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    maker, owner, sharee = [await _member(stack, uniq) for _ in range(3)]
    template = await _make_template(maker.api, uniq)
    await _share(maker, _template_path(template), owner)
    state = await _make_state(owner.api, uniq)
    await _attach(owner.api, state, template)
    await _share(owner, _state_path(state), sharee)
    data = {"note": "kept", "box": {"count": 2}}
    await owner.api.put(_record_path(state), json=data)

    await maker.api.post(_template_path(template, "/unshare"))

    gone = (404, out_of_reach("state template", template))
    declarations: _Door = ("PATCH", _state_path(state, f"/attachments/{template}"), {"declarations": {}})
    # The templates are asked of the state's owner, whoever acts.
    await _refused_alike(sharee.api, _template_uses(state), gone)
    await _refused_alike(owner.api, [*_template_uses(state), declarations], gone)
    reads = await _answers(owner.api, [*_read_doors(state, template), *_record_reads(state)])
    assert reads == dict.fromkeys(reads, 200)
    assert (await sharee.api.get(_record_path(state)))["data"] == data
    await _share(owner, _state_path(state), sharee, maker)
    widened = {"type": "object", "properties": {"note": {"type": "string"}, "more": {"type": "string"}}}
    await owner.api.put(_state_path(state), json=_declaration(widened))

    # Its owner deletes it once the others let it go, and is told how many, never which.
    held = f"state template {template} is attached on 1 state(s) of others — their owners detach theirs"
    row = (await _named(maker.api, "/api/state-templates"))[template]
    assert (row["attached_to_own"], row["attached_to_others"], row["delete_refusal"]) == (0, 1, held)
    assert await refusal_of(maker.api, "DELETE", _template_path(template)) == (409, held)
    detaching = {"migration": {"program": "del(.box)"}}
    await owner.api.delete(_state_path(state, f"/attachments/{template}"), json=detaching)
    await maker.api.delete(_template_path(template))
    await sharee.api.request("PATCH", _record_path(state), json={"more": "written"})
    assert (await owner.api.get(_record_path(state)))["data"] == {"note": "kept", "more": "written"}


async def test_a_state_under_a_disabled_template_refuses_each_use_of_it_as_disabled(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, admin = await _member(stack, uniq), await _member(stack, uniq, "admin")
    state, template = await _make_state(owner.api, uniq), await _make_template(owner.api, uniq)
    await _attach(owner.api, state, template)
    await owner.api.put(_record_path(state), json={"note": "kept"})

    await act_on_team_thing(admin.api, _TEMPLATES, template, "disable")

    await _refused_alike(owner.api, _template_uses(state), (409, f"state template {template} is disabled"))
    assert (await owner.api.get(_record_path(state)))["data"] == {"note": "kept"}
    await act_on_team_thing(admin.api, _TEMPLATES, template, "enable")
    await owner.api.request("PATCH", _record_path(state), json={"note": "written"})


# -- the library -----------------------------------------------------------------------------------


async def test_a_shared_file_s_def_runs_with_the_private_def_it_calls_which_no_sharee_names(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    prefix = uniq("lib")
    shared, private = f"{prefix}/shared.jq", f"{prefix}/private.jq"
    typed = f"# adds the step\ndef {prefix}_plus:\n  . + {prefix}_step;\n"
    await put_jq_library(owner.api, {shared: typed, private: f"def {prefix}_step: 10;\n"})
    await _share(owner, f"{JQ_LIBRARY_FILES_PATH}/{shared}", sharee)

    rows = await jq_library_files(sharee.api)
    copy = f"def {prefix}_plus:\n  . + {prefix}_step;"
    assert private not in rows
    assert (rows[shared]["owner"], rows[shared]["text"], rows[shared]["source"]) == (owner.principal, copy, None)
    own = (await jq_library_files(owner.api))[shared]
    assert (own["text"], own["source"]) == (copy, typed)

    state = await _make_state(sharee.api, uniq)
    template = await _make_template(sharee.api, uniq, _reading(f"(.count // 1) | {prefix}_plus"))
    await _attach(sharee.api, state, template)
    program = _record_path(state, "/template-jq/read")
    for port in (stack.port_a, stack.port_b):
        assert (await sharee.api.at(stack.base_url(port)).get(program))["value"] == 11

    naming = _template_name(uniq)
    document = _document(naming, _reading(f"{prefix}_step"))
    assert await refusal_of(sharee.api, "PUT", _template_path(naming), json={"document": document}) == (
        422,
        f"template {naming!r} template_jq 'read' is refused: {prefix}_step/0 is not defined",
    )
    calling = f"{prefix}/calling.jq"
    files = {calling: f"def {prefix}_twice: {prefix}_step * 2;\n"}
    assert await refusal_of(sharee.api, "PUT", JQ_LIBRARY_FILES_PATH, json={"files": files}) == (
        422,
        f"jq library file {calling}: {prefix}_step/0 is not defined",
    )

    # Taken back, the def leaves the sharee's view and nothing of theirs changes: the call is refused as it composes.
    await owner.api.post(f"{JQ_LIBRARY_FILES_PATH}/{shared}/unshare")
    status, text = await refusal_of(sharee.api.at(stack.base_url(stack.port_b)), "GET", program)
    assert status == 422, text
    assert f"{prefix}_plus/0 is not defined" in text
    assert template in await _named(sharee.api, "/api/state-templates")


async def test_a_disabled_file_s_defs_are_in_no_view_and_hold_their_names(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    owner, other = await _member(stack, uniq), await _member(stack, uniq)
    admin = await _member(stack, uniq, "admin")
    name = uniq("held")
    key = f"{name}/one.jq"
    await put_jq_library(owner.api, {key: f"def {name}: 1;\n"})
    template = _template_name(uniq)
    body = {"document": _document(template, _reading(name))}
    second = {"files": {f"{name}/two.jq": f"def {name}: 2;\n"}}
    twice = f"jq library def {name}/0 is defined twice: in "

    status, text = await refusal_of(other.api, "PUT", JQ_LIBRARY_FILES_PATH, json=second)
    assert (status, text.startswith(twice)) == (422, True), text

    await act_on_team_thing(admin.api, _FILES, key, "disable")
    assert (await jq_library_files(owner.api))[key]["enabled"] is False
    assert await refusal_of(owner.api, "PUT", _template_path(template), json=body) == (
        422,
        f"template {template!r} template_jq 'read' is refused: {name}/0 is not defined",
    )
    status, text = await refusal_of(other.api, "PUT", JQ_LIBRARY_FILES_PATH, json=second)
    assert (status, text.startswith(twice)) == (422, True), text

    await act_on_team_thing(admin.api, _FILES, key, "enable")
    await owner.api.put(_template_path(template), json=body)


async def test_a_put_of_one_s_files_replaces_one_s_own_alone(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, other = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    prefix = uniq("own")
    first, second, theirs = f"{prefix}/first.jq", f"{prefix}/second.jq", f"{prefix}/theirs.jq"
    await put_jq_library(other.api, {theirs: f"def {prefix}_theirs: 0;\n"})
    await put_jq_library(owner.api, {first: f"def {prefix}_first: 1;\n"})

    replaced = await put_jq_library(owner.api, {second: f"def {prefix}_second: 2;\n"})

    assert (replaced["written"], replaced["deleted"], replaced["kept"]) == ([second], [first], 0)
    assert await own_jq_library(owner.api) == {second: f"def {prefix}_second: 2;\n"}
    assert await own_jq_library(other.api) == {theirs: f"def {prefix}_theirs: 0;\n"}


# -- a change of owner, and the right a stored text is read with -----------------------------------


async def test_a_transferred_state_keeps_what_is_under_it_and_asks_its_templates_of_its_new_owner(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = ownership_stack
    former, receiver = await _member(stack, uniq), await _member(stack, uniq)
    admin = await _member(stack, uniq, "admin")
    state, template = await _make_state(former.api, uniq), await _make_template(former.api, uniq)
    await _attach(former.api, state, template)
    await former.api.put(_record_path(state), json={"note": "kept", "box": {"count": 2}})
    before = await former.api.get(_state_path(state, "/attachments"))

    await act_on_team_thing(admin.api, _STATES, state, "transfer", to=receiver.principal)

    row = (await _named(receiver.api, "/api/states"))[state]
    assert (row["owner"], row["transferred_by"]) == (receiver.principal, admin.principal)
    assert row["transferred_at"] is not None
    assert await receiver.api.get(_state_path(state, "/attachments")) == before
    assert (await receiver.api.get(_record_path(state)))["data"] == {"note": "kept", "box": {"count": 2}}
    refused = await refusal_of(former.api, "GET", _state_path(state))
    assert refused == (404, out_of_reach("state", state))
    writing: _Door = ("PATCH", _record_path(state), {"note": "written"})
    await _refused_alike(receiver.api, [writing], (404, out_of_reach("state template", template)))

    await act_on_team_thing(admin.api, _TEMPLATES, template, "transfer", to=receiver.principal)
    await receiver.api.request("PATCH", _record_path(state), json={"note": "written"})
    assert (await receiver.api.get(_record_path(state, "/template-jq/size")))["value"] == 2


async def test_a_stored_text_is_read_with_the_right_of_the_record_that_holds_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    schema, program = [uniq(prefix).replace("_", "-") for prefix in ("schema", "program")]
    for name, text in (
        (schema, '{"type": "object", "properties": {"note": {"type": "string"}}}'),
        (program, "(.count // 0) + 100"),
    ):
        await owner.api.post("/api/storage/resources", json={"id": name, "content_text": text})
    state = uniq("state")
    await owner.api.put(_state_path(state), json=_declaration({"id": schema}))
    template = await _make_template(owner.api, uniq, {"read": {"purpose": "input", "jq": {"id": program}}})
    await _attach(owner.api, state, template)
    await _share(owner, _state_path(state), sharee)

    # Neither file is the sharee's to name, and both serve the state they use.
    naming = _declaration({"id": schema})
    assert (await refusal_of(sharee.api, "PUT", _state_path(uniq("state")), json=naming))[0] == 422
    await sharee.api.put(_record_path(state), json={"note": "written"})
    await sharee.api.put(_record_path(state), json={"note": 1}, expect=422)
    assert (await sharee.api.get(_record_path(state, "/template-jq/read")))["value"] == 100


async def test_a_schema_that_is_no_json_is_refused_naming_its_holder_and_the_file(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await _member(ownership_stack, uniq)
    file = uniq("schema").replace("_", "-")
    await owner.api.post("/api/storage/resources", json={"id": file, "content_text": "no schema"})
    state, template = uniq("state"), _template_name(uniq)
    unread = f"schema: its stored id {file!r} did not render to valid JSON: "

    refusals = {
        "state": await refusal_of(owner.api, "PUT", _state_path(state), json=_declaration({"id": file})),
        "template": await refusal_of(
            owner.api, "PUT", _template_path(template), json={"document": _document(template, {}, schema={"id": file})}
        ),
    }

    assert {kind: status for kind, (status, _text) in refusals.items()} == {"state": 422, "template": 422}, refusals
    assert refusals["state"][1].startswith(f"state {state!r} {unread}"), refusals
    assert refusals["template"][1].startswith(f"template {template!r} {unread}"), refusals
    assert state not in await _named(owner.api, "/api/states")
    assert template not in await _named(owner.api, "/api/state-templates")


# -- the attachment --------------------------------------------------------------------------------


async def test_an_attachment_keeps_its_author_s_parameters_and_reads_the_template_s_defaults(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await _member(ownership_stack, uniq)

    def parameters(default: int) -> dict[str, Any]:
        return {"limit": {"schema": {"type": "integer"}, "default": default}}

    programs = _reading("$parameters.limit")
    template = await _make_template(owner.api, uniq, programs, parameters=parameters(3))
    silent, given = await _make_state(owner.api, uniq), await _make_state(owner.api, uniq)
    await _attach(owner.api, silent, template)
    await _attach(owner.api, given, template, parameters={"limit": 5})

    async def read() -> dict[str, tuple[dict[str, Any], int]]:
        """What each state's attachment stores, and the limit its program reads."""
        return {
            state: (
                (await owner.api.get(_state_path(state, f"/attachments/{template}")))["parameters"],
                (await owner.api.get(_record_path(state, "/template-jq/read")))["value"],
            )
            for state in (silent, given)
        }

    assert await read() == {silent: ({}, 3), given: ({"limit": 5}, 5)}
    replaced = _document(template, programs, parameters=parameters(7))
    await owner.api.put(f"{_template_path(template)}?replace=true", json={"document": replaced})
    assert await read() == {silent: ({}, 7), given: ({"limit": 5}, 5)}


async def test_the_check_of_an_attach_answers_as_the_attach_does_and_writes_nothing(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await _member(ownership_stack, uniq)
    limit = {"limit": {"schema": {"type": "integer"}, "default": 3}}
    state, template = await _make_state(owner.api, uniq), await _make_template(owner.api, uniq, parameters=limit)
    attachment = _state_path(state, f"/attachments/{template}")

    async def both(body: dict[str, Any]) -> tuple[int, str]:
        """The refusal the check and the attach answer alike."""
        checked = await refusal_of(owner.api, "POST", f"{attachment}/check", json=body)
        assert checked == await refusal_of(owner.api, "PUT", attachment, json=body)
        return checked

    for path in ([], ["box"]):
        admitted = await owner.api.post(f"{attachment}/check", json={"path": path})
        assert admitted == {"state": state, "template": template, "admitted": True}
    assert (await both({"path": ["box"], "parameters": {"limit": "many"}}))[0] == 422
    assert await owner.api.get(_state_path(state, "/attachments")) == []

    await _attach(owner.api, state, template)
    status, text = await both({"path": ["other"]})
    assert status == 409, text
    assert text.startswith(f"template {template!r} is already attached on state {state!r}"), text


# -- names -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Upper", "_led", "dot.ted", "sp ace"])
async def test_a_state_name_outside_its_law_is_refused_as_typed(
    ownership_stack: TaiStack, uniq: Callable[[str], str], name: str
) -> None:
    owner = await _member(ownership_stack, uniq)

    status, text = await refusal_of(owner.api, "PUT", _state_path(quote(name)), json=_declaration())

    assert status == 422, text
    assert f"state name {name!r} must match {_STATE_NAME_LAW}" in text
    assert name not in await _named(owner.api, "/api/states")


@pytest.mark.parametrize("name", ["Upper", "1st", "under_score", "double--dash", "ends-", "t" * 64])
async def test_a_template_name_outside_its_law_is_refused_as_typed(
    ownership_stack: TaiStack, uniq: Callable[[str], str], name: str
) -> None:
    owner = await _member(ownership_stack, uniq)

    body = {"document": _document(name)}
    status, text = await refusal_of(owner.api, "PUT", _template_path(name), json=body)

    assert status == 422, text
    assert f"template name {name!r} must match {_TEMPLATE_NAME_LAW}" in text
    assert name not in await _named(owner.api, "/api/state-templates")


async def test_a_file_s_key_ends_in_jq_and_is_kept_as_typed(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = await _member(ownership_stack, uniq)
    name = uniq("key")
    text = f"def {name}: 1;\n"

    refused = await refusal_of(owner.api, "PUT", JQ_LIBRARY_FILES_PATH, json={"files": {f"{name}.txt": text}})
    assert refused == (400, f"jq library file key '{name}.txt' must end with '.jq'")

    await put_jq_library(owner.api, {f"{name}/Mixed-Case_1.jq": text})
    assert await own_jq_library(owner.api) == {f"{name}/Mixed-Case_1.jq": text}


# -- the holders -----------------------------------------------------------------------------------


def _binding_preset(name: str, state: str) -> dict[str, Any]:
    return {
        "name": name,
        "base_tool": "e2e_echo",
        "description": f"binds {state}",
        "fixed_kwargs": {"payload": name},
        "state_binding": {"states": [{"state": state}]},
    }


async def test_a_state_a_sharee_s_preset_binds_is_kept_and_told_to_each_reader_in_their_reach(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    state, preset = await _make_state(owner.api, uniq), uniq("preset")
    await _share(owner, _state_path(state), sharee)
    await sharee.api.post("/api/presets", json=_binding_preset(preset, state))

    (counted,) = await owner.api.get(_state_path(state, "/consumers"))
    assert (counted["kind"], counted["summary"]) == ("preset", "preset: 1 you may not read")
    assert preset not in repr(counted)
    (named,) = await sharee.api.get(_state_path(state, "/consumers"))
    assert (named["name"], named["summary"]) == (preset, f"preset {preset!r} binds state {state!r}")
    assert (await owner.api.get(_state_path(state, "/stats")))["consumers"] == 1

    assert await refusal_of(owner.api, "DELETE", _state_path(state)) == (
        409,
        f"state {state!r} cannot be deleted — held by:\n- preset: 1 you may not read\n"
        "ask their owners to remove those references first",
    )
    await sharee.api.delete(f"/api/presets/{preset}")
    await owner.api.delete(_state_path(state))


# -- the shipped template --------------------------------------------------------------------------


@pytest.mark.needs("setting:fixture-seams")
async def test_a_shipped_template_is_the_deployment_s_and_everyone_s_to_use(seams_stack: TaiStack) -> None:
    row = (await _named(seams_stack.api(), "/api/state-templates"))["e2e-seed-template"]

    assert (row["owner"], row["visibility"], row["shared_with"]) == ("deployment", "shared", "*")
    assert (row["enabled"], row["shipped_default"]) == (True, True)


# -- the command line ------------------------------------------------------------------------------


async def test_the_command_groups_print_one_row_a_record_and_share(
    ownership_stack: TaiStack, uniq: Callable[[str], str], tmp_path: Path
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    _, token = await mint_owned(owner.api, uniq)

    def tai(*args: str) -> CompletedProcess[str]:
        return run_tai(stack.origin(), token, tmp_path, *args, json_flag=False)

    states = [uniq("state") for _ in range(2)]
    for name in states:
        await owner.api.put(_state_path(name), json=_declaration(description="first line\nsecond line"))
    templates = [await _make_template(owner.api, uniq, description="first line\nsecond line") for _ in range(2)]
    prefix = uniq("cli")
    tree = tmp_path / "library"
    texts = {f"{prefix}/{one}.jq": f"# {one}\ndef {prefix}_{one}:\n  1;\n" for one in ("one", "two")}
    for key, text in texts.items():
        path = tree / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    cli_text(tai("jq-library", "put", "--dir", str(tree)))
    assert await own_jq_library(owner.api) == texts

    for group, column, names in (
        ("states", "name", states),
        ("state-templates", "name", templates),
        ("jq-library", "key", list(texts)),
    ):
        printed = cli_text(tai(group, "list"))
        rows = {row[column]: row["owner"] for row in table_rows(printed)}
        assert rows == dict.fromkeys(names, owner.principal), printed
        # The header, its rule, and one line a record.
        assert len(printed.rstrip("\n").split("\n")) == 2 + len(names), printed

    for group, path, name in (
        ("states", "/api/states", states[0]),
        ("state-templates", "/api/state-templates", templates[0]),
        ("jq-library", JQ_LIBRARY_FILES_PATH, next(iter(texts))),
    ):

        async def reached(path: str = path) -> set[str]:
            return {row.get("name") or row["key"] for row in await sharee.api.get(path)}

        cli_text(tai(group, "share", name, "--with", sharee.principal))
        assert name in await reached(), group
        cli_text(tai(group, "unshare", name))
        assert name not in await reached(), group

    # A file prints as its owner typed it, and to a sharee as the copy the library runs.
    key = next(iter(texts))
    assert cli_text(tai("jq-library", "get", key)) == texts[key]
    await _share(owner, f"{JQ_LIBRARY_FILES_PATH}/{key}", sharee)
    _, sharee_token = await mint_owned(sharee.api, uniq)
    printed = run_tai(stack.origin(), sharee_token, tmp_path, "jq-library", "get", key, json_flag=False)
    assert cli_text(printed) == f"def {prefix}_one:\n  1;"


# -- the backup ------------------------------------------------------------------------------------


async def test_a_restore_brings_back_each_record_with_its_owner_its_sharing_and_its_texts(
    ownership_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = ownership_stack.api()
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    prefix = uniq("bak")
    key, text = f"{prefix}/base.jq", f"# the base\ndef {prefix}_base: 40;\n"
    await put_jq_library(owner.api, {key: text})
    template, jq = _template_name(uniq), f"# plus\ndef {prefix}_plus: {prefix}_base + 2;\n"
    document = _document(template, _reading(f"{prefix}_plus"))
    await owner.api.put(_template_path(template), json={"document": document, "jq": jq})
    state = await _make_state(owner.api, uniq)
    await _attach(owner.api, state, template)
    await owner.api.put(_record_path(state), json={"note": "kept"})
    for path in (_state_path(state), _template_path(template), f"{JQ_LIBRARY_FILES_PATH}/{key}"):
        await _share(owner, path, sharee)

    async def standing() -> dict[str, Any]:
        """What the owner reads of the three, less the time of the state's last write."""
        declared = (await _named(owner.api, "/api/states"))[state]
        return {
            "state": {field: value for field, value in declared.items() if field != "updated_at"},
            "attachments": await owner.api.get(_state_path(state, "/attachments")),
            "record": (await owner.api.get(_record_path(state)))["data"],
            "template": (await _named(owner.api, "/api/state-templates"))[template],
            "texts": await owner.api.get(_template_path(template)),
            "file": (await jq_library_files(owner.api))[key],
        }

    before = await standing()
    assert (before["texts"]["jq"], before["file"]["source"]) == (jq, text)

    sections = ["jq_library", "states"]
    export = await root.request_raw("POST", "/api/backup/export", json={"sections": sections})
    assert export.status_code == 200, export.text
    backup = export.json()
    assert backup["errors"] == {}, backup["errors"]
    archived, library = backup["sections"]["states"], backup["sections"]["jq_library"]
    # This case's rows alone, so that the restore reaches nothing another case holds.
    files = {f"files/{key}", f"state-templates/{template}.jq"}
    own = {
        **archived,
        "templates": [row for row in archived["templates"] if row["name"] == template],
        "template_programs": {template: archived["template_programs"][template]},
        "declarations": [row for row in archived["declarations"] if row["name"] == state],
        **{
            entity: [row for row in archived[entity] if row["state"] == state]
            for entity in ("attachments", "aliases", "records")
        },
    }
    document = {
        **backup,
        "sections": {
            "jq_library": {**library, "files": {name: library["files"][name] for name in files}},
            "states": own,
        },
    }
    (template_row,), (state_row,) = own["templates"], own["declarations"]
    uploaded = library["files"][f"files/{key}"]
    assert (template_row["jq_source"], uploaded["source"]) == (jq, text)
    assert uploaded["text"] == f"def {prefix}_base: 40;"
    assert library["files"][f"state-templates/{template}.jq"] == {"text": f"def {prefix}_plus: {prefix}_base + 2;"}
    for ownership in (template_row["ownership"], state_row["ownership"], uploaded["ownership"]):
        assert (ownership["owner"], ownership["shared_with"]) == (owner.principal, [sharee.principal])

    await owner.api.delete(_state_path(state))
    await owner.api.delete(_template_path(template))
    await put_jq_library(owner.api, {})
    body = {"document": document, "sections": sections, "mode": "skip"}
    result = await root.post("/api/backup/import", json=body)
    assert {name: result["sections"][name]["errors"] for name in sections} == {"jq_library": [], "states": []}, result

    assert await standing() == before
    assert (await sharee.api.get(_record_path(state, "/template-jq/read")))["value"] == 42


# -- what it costs ---------------------------------------------------------------------------------


async def _seconds(act: Awaitable[Any]) -> float:
    """How long ``act`` takes to answer."""
    started = time.monotonic()
    await act
    return time.monotonic() - started


async def _median_seconds(acts: Sequence[Callable[[], Awaitable[Any]]]) -> float:
    """The median time of ``acts``, each made and awaited in turn."""
    return round(median([await _seconds(act()) for act in acts]), 4)


async def _alternating_seconds(
    first: Callable[[], Awaitable[Any]], second: Callable[[], Awaitable[Any]]
) -> tuple[float, float]:
    """The median time of ``first`` and of ``second``, the two done one after the other each round."""
    taken = [(await _seconds(first()), await _seconds(second())) for _ in range(_ROUNDS)]
    return round(median([one for one, _ in taken]), 4), round(median([other for _, other in taken]), 4)


async def test_the_attach_s_check_is_timed_beside_the_attach(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner = await _member(ownership_stack, uniq)
    template = await _make_template(owner.api, uniq)
    attachments = [_state_path(await _make_state(owner.api, uniq), f"/attachments/{template}") for _ in range(_ROUNDS)]
    body = {"path": ["box"]}

    checks = [lambda path=path: owner.api.post(f"{path}/check", json=body) for path in attachments]
    attaches = [lambda path=path: owner.api.put(path, json=body) for path in attachments]

    record_property("attach_check_seconds", await _median_seconds(checks))
    record_property("attach_seconds", await _median_seconds(attaches))


# A liveness bound: the whole fleet applies each write, and Celery restarts its pool for each.
@pytest.mark.timeout(300)
@pytest.mark.parametrize("kind", [_STATES, _TEMPLATES, _FILES])
async def test_the_ownership_acts_are_timed_beside_a_write_of_the_record(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record, kind: str
) -> None:
    stack = ownership_stack
    owner, sharee = await _member(stack, uniq), await _member(stack, uniq)
    admin = await _member(stack, uniq, "admin")
    if kind == _STATES:
        name = await _make_state(owner.api, uniq)
        path = _state_path(name)
        writes = [
            lambda one=one: owner.api.put(path, json=_declaration(description=f"write {one}")) for one in range(_ROUNDS)
        ]
    elif kind == _TEMPLATES:
        name = await _make_template(owner.api, uniq)
        path = _template_path(name)
        documents = [{"document": _document(name, description=f"write {one}")} for one in range(_ROUNDS)]
        writes = [lambda body=body: owner.api.put(f"{path}?replace=true", json=body) for body in documents]
    else:
        prefix = uniq("timed")
        name = f"{prefix}.jq"
        path = f"{JQ_LIBRARY_FILES_PATH}/{name}"
        await put_jq_library(owner.api, {name: f"def {prefix}: 0;\n"})
        writes = [
            lambda one=one: put_jq_library(owner.api, {name: f"def {prefix}: {one};\n"})
            for one in range(1, _ROUNDS + 1)
        ]

    record_property(f"{kind}_write_seconds", await _median_seconds(writes))
    shared, unshared = await _alternating_seconds(
        lambda: owner.api.post(f"{path}/share", json={"with": [sharee.principal]}),
        lambda: owner.api.post(f"{path}/unshare"),
    )
    record_property(f"{kind}_share_seconds", shared)
    record_property(f"{kind}_unshare_seconds", unshared)
    disabled, enabled = await _alternating_seconds(
        lambda: act_on_team_thing(admin.api, kind, name, "disable"),
        lambda: act_on_team_thing(admin.api, kind, name, "enable"),
    )
    record_property(f"{kind}_disable_seconds", disabled)
    record_property(f"{kind}_enable_seconds", enabled)
    given, returned = await _alternating_seconds(
        lambda: act_on_team_thing(admin.api, kind, name, "transfer", to=sharee.principal),
        lambda: act_on_team_thing(admin.api, kind, name, "transfer", to=owner.principal),
    )
    record_property(f"{kind}_transfer_seconds", round(median([given, returned]), 4))


# A liveness bound: the whole fleet applies each write, and Celery restarts its pool for each.
@pytest.mark.timeout(300)
async def test_a_template_s_share_is_timed_over_one_and_over_twenty_attached_states(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)

    for attached in (1, 20):
        template = await _make_template(owner.api, uniq)
        for _ in range(attached):
            await _attach(owner.api, await _make_state(owner.api, uniq), template)
        path = _template_path(template)
        shared, unshared = await _alternating_seconds(
            lambda path=path: owner.api.post(f"{path}/share", json={"with": [sharee.principal]}),
            lambda path=path: owner.api.post(f"{path}/unshare"),
        )
        record_property(f"template_share_over_{attached}_seconds", shared)
        record_property(f"template_unshare_over_{attached}_seconds", unshared)
        row = (await _named(owner.api, "/api/state-templates"))[template]
        assert (row["attached_to_own"], row["attached_to_others"]) == (attached, 0)


async def test_a_use_under_a_shared_template_is_timed_beside_one_under_the_owner_s_own(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    maker, owner = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    shared, own = await _make_template(maker.api, uniq), await _make_template(owner.api, uniq)
    await _share(maker, _template_path(shared), owner)

    for label, template in (("shared", shared), ("own", own)):
        state = await _make_state(owner.api, uniq)
        await _attach(owner.api, state, template)
        await owner.api.put(_record_path(state), json={"box": {"count": 2}})
        program = _record_path(state, "/template-jq/size")
        assert (await owner.api.get(program))["value"] == 2
        reads = [lambda program=program: owner.api.get(program)] * 20
        record_property(f"use_under_{label}_template_seconds", await _median_seconds(reads))
        writes = [
            lambda state=state, one=one: owner.api.request("PATCH", _record_path(state), json={"note": str(one)})
            for one in range(20)
        ]
        record_property(f"write_under_{label}_template_seconds", await _median_seconds(writes))


@dataclass(frozen=True)
class _Composer:
    """A caller with a state whose one attached template's program is given a new text at each round."""

    api: ApiClient
    template: str
    program: str

    @classmethod
    async def make(cls, api: ApiClient, uniq: Callable[[str], str]) -> _Composer:
        state, template = await _make_state(api, uniq), await _make_template(api, uniq, _reading("0"))
        await _attach(api, state, template)
        return cls(api, template, _record_path(state, "/template-jq/read"))

    async def first_run_seconds(self, text: str, value: int) -> float:
        """The time of the first run of the program at ``text``, which answers ``value``."""
        body = {"document": _document(self.template, _reading(text))}
        await self.api.put(f"{_template_path(self.template)}?replace=true", json=body)
        started = time.monotonic()
        answered = await self.api.get(self.program)
        taken = time.monotonic() - started
        assert answered["value"] == value
        return taken


async def _record_first_runs(
    composers: dict[str, _Composer], text: Callable[[int], str], value: Callable[[int], int], record: _Record
) -> None:
    """Record each composer's median first run of one program, its text new at each round."""
    taken: dict[str, list[float]] = {label: [] for label in composers}
    for one in range(_ROUNDS):
        for label, composer in composers.items():
            taken[label].append(await composer.first_run_seconds(text(one), value(one)))
    for label, seconds in taken.items():
        record(f"{label}_seconds", round(median(seconds), 4))


async def test_one_program_is_timed_as_two_members_views_compose_it(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    prefix = uniq("view")
    key = f"{prefix}.jq"
    await put_jq_library(owner.api, {key: f"def {prefix}_plus($n): . + $n;\n"})
    await _share(owner, f"{JQ_LIBRARY_FILES_PATH}/{key}", sharee)

    composers = {
        "composed_in_the_owner_s_view": await _Composer.make(owner.api, uniq),
        "composed_in_a_sharee_s_view": await _Composer.make(sharee.api, uniq),
    }
    await _record_first_runs(composers, lambda one: f"{one} | {prefix}_plus(1)", lambda one: one + 1, record_property)


async def test_one_program_is_timed_as_the_deployment_s_view_composes_it(
    core_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    api = core_stack.api()
    prefix = uniq("view")
    await put_jq_library_file(api, f"{prefix}.jq", f"def {prefix}_plus($n): . + $n;\n")

    composers = {
        "composed_in_the_deployment_s_view": await _Composer.make(api, uniq),
        "composed_again_in_the_deployment_s_view": await _Composer.make(api, uniq),
    }
    await _record_first_runs(composers, lambda one: f"{one} | {prefix}_plus(1)", lambda one: one + 1, record_property)


async def test_a_private_def_reached_through_twenty_shared_ones_is_timed_for_a_sharee_beside_the_owner(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner, sharee = await _member(ownership_stack, uniq), await _member(ownership_stack, uniq)
    prefix = uniq("reach")
    shared = f"{prefix}/shared.jq"
    defs = "".join(f"def {prefix}_{one}: {prefix}_step + {one};\n" for one in range(20))
    await put_jq_library(owner.api, {shared: defs, f"{prefix}/private.jq": f"def {prefix}_step: 1;\n"})
    await _share(owner, f"{JQ_LIBRARY_FILES_PATH}/{shared}", sharee)
    calls = ", ".join(f"{prefix}_{one}" for one in range(20))

    composers = {
        "twenty_shared_defs_for_the_owner": await _Composer.make(owner.api, uniq),
        "twenty_shared_defs_for_a_sharee": await _Composer.make(sharee.api, uniq),
    }
    # Each def is one more than its place: twenty of them are 1 + 2 + ... + 20.
    await _record_first_runs(composers, lambda one: f"[{calls}, {one}] | add", lambda one: 210 + one, record_property)


async def test_a_change_of_one_file_is_timed_beside_a_change_of_all(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner = await _member(ownership_stack, uniq)
    prefix = uniq("whole")

    def library(changed: int, version: int, standing: int = 0) -> dict[str, str]:
        """Twenty files, the first ``changed`` of them at ``version`` and the others at ``standing``."""
        return {
            f"{prefix}/{one}.jq": f"def {prefix}_{one}: {version if one < changed else standing};\n"
            for one in range(20)
        }

    await put_jq_library(owner.api, library(20, 0))
    one_written = await put_jq_library(owner.api, library(1, 1))
    assert len(one_written["written"]) == 1

    rounds = range(2, _ROUNDS + 2)
    ones = [lambda version=version: put_jq_library(owner.api, library(1, version)) for version in rounds]
    record_property("one_file_of_twenty_seconds", await _median_seconds(ones))
    alls = [lambda version=version: put_jq_library(owner.api, library(20, version + 100)) for version in rounds]
    record_property("twenty_files_of_twenty_seconds", await _median_seconds(alls))


# A liveness bound: the hundred presets are each a write the whole fleet applies, and Celery
# restarts its pool for each.
@pytest.mark.timeout(900)
async def test_a_state_s_holders_are_timed_over_a_hundred_presets(
    ownership_stack: TaiStack, uniq: Callable[[str], str], record_property: _Record
) -> None:
    owner = await _member(ownership_stack, uniq)
    state = await _make_state(owner.api, uniq)
    consumers, stats = _state_path(state, "/consumers"), _state_path(state, "/stats")

    async def record(presets: int) -> None:
        for label, path in (("consumers", consumers), ("stats", stats)):
            reads = [lambda path=path: owner.api.get(path)] * _ROUNDS
            record_property(f"{label}_over_{presets}_presets_seconds", await _median_seconds(reads))
        assert len(await owner.api.get(consumers)) == presets

    await record(0)
    for one in range(100):
        await owner.api.post("/api/presets", json=_binding_preset(uniq(f"preset-{one}"), state))
    await record(100)
