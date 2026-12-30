"""The variables a code tool's function reads by name, on the real docker provider with the published command image:

- a call is given its owner's value whoever calls, the names of the tool's field and no other, in no environment
  variable and no file;
- a replaced value, and an edit of the field, reach the next call;
- a variable its owner may not use any more, or that has no value, fails the call before the function runs;
- a secret that changes owner fails every call that reads it until its new owner enters a value, and a tool that changes
  owner reads each name with its new owner's right;
- a call of a tool that names no variable, one and ten is timed, each figure a property of the case in the run's report.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator

import pytest

from tai42_e2e.principals import display_name_of
from tai42_e2e.seeded_records import seed_variable
from tai42_e2e.seeding import SeededKey
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import act_on_team_thing
from tai42_e2e.topology import Infra

from ._code_tool_support import CodeTool, connect, definition_of, edit, make_code_tool, medians_in_turns, record_figures
from ._command_support import (
    Move,
    api_of,
    ask,
    booted_docker_command_stack,
    call_refusal,
    kept,
    transferred,
)

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

#: Reads each name asked of it, and looks for a value where none may be.
_READER = """
import os
from pathlib import Path

from tai42_code_tool import variables


def read(names: list[str]) -> dict[str, str]:
    return {name: variables[name] for name in names}


def refused(name: str) -> dict[str, bool]:
    try:
        variables[name]
    except KeyError:
        return {"refused": True}
    return {"refused": False}


def traces(name: str) -> dict[str, list[str]]:
    value = variables[name]
    places = [Path.cwd().parent, Path.home(), Path("/tmp")]
    files = [path for place in places for path in place.rglob("*") if path.is_file()]
    return {
        "environment": [key for key, held in os.environ.items() if value in held],
        "files": [str(path) for path in files if value.encode() in path.read_bytes()],
    }


def write(path: str) -> dict[str, bool]:
    Path(path).write_text("ran")
    return {"written": True}


def exists(path: str) -> dict[str, bool]:
    return {"exists": Path(path).exists()}
"""

_TIMED_CALLS = 10


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(infra, tmp_path_factory.mktemp("code-variables"))


# -- helpers ---------------------------------------------------------------------------------------


def _variable(
    stack: TaiStack, uniq: Callable[[str], str], owner: SeededKey, value: str, *, secret: bool = False
) -> str:
    """A variable of ``owner``'s holding ``value``; its name."""
    name = uniq("var").upper()
    seed_variable(stack, name, value, owner=owner.owner_id, secret=secret)
    return name


async def _share(stack: TaiStack, owner: SeededKey, name: str, *sharees: SeededKey) -> None:
    body = {"with": [sharee.owner_id for sharee in sharees]}
    await api_of(stack, owner).post(f"/api/variables/{name}/share", json=body)


async def _disabled_while_shared(stack: TaiStack, owner: SeededKey, name: str) -> None:
    """Disable ``owner``'s shared variable ``name``, which stays shared as it was.

    An administrator disables a private variable alone; its owner shares it again while it is disabled.
    """
    api, path = api_of(stack, owner), f"/api/variables/{name}"
    shared_with = (await api.get(path))["shared_with"]
    await api.post(f"{path}/unshare")
    await act_on_team_thing(stack.api(), "variables", name, "disable")
    await api.post(f"{path}/share", json={"with": shared_with})


async def _transferred_while_shared(
    stack: TaiStack, former: SeededKey, things: list[tuple[str, str]], to: SeededKey
) -> SeededKey:
    """An administrator transfers each shared variable of ``things`` to ``to``, disabled for the act alone."""
    for _kind, name in things:
        await _disabled_while_shared(stack, former, name)
    receiver = await transferred(stack, former, things, to)
    for kind, name in things:
        await act_on_team_thing(stack.api(), kind, name, "enable")
    return receiver


async def _read(stack: TaiStack, tool: CodeTool, caller: SeededKey, *names: str) -> dict[str, str]:
    """What the function reads of ``names``, the same on both replicas."""
    ports = (stack.port_a, stack.port_b)
    first, second = [
        await ask(stack, tool.served("read"), caller.token, replica_port=port, names=list(names)) for port in ports
    ]
    assert first == second
    return first


# -- what a call is given --------------------------------------------------------------------------


async def test_a_call_reads_its_owner_s_values_whoever_calls(stack: TaiStack, uniq: Callable[[str], str]) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    secret, plain = _variable(stack, uniq, owner, "secret-value", secret=True), _variable(stack, uniq, owner, " a\n b ")
    unnamed = _variable(stack, uniq, owner, "unnamed-value")
    definition = definition_of(_READER, variables=[secret, plain])
    tool = await make_code_tool(stack, uniq, owner, definition, sharees=[sharee])

    for caller in (owner, sharee):
        assert await _read(stack, tool, caller, secret, plain) == {secret: "secret-value", plain: " a\n b "}
        # The owner's right to a variable gives the code nothing its field does not name.
        assert await ask(stack, tool.served("refused"), caller.token, name=unnamed) == {"refused": True}
    assert await ask(stack, tool.served("traces"), owner.token, name=secret) == {"environment": [], "files": []}


async def test_a_replaced_value_and_an_edited_field_reach_the_next_call(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner = person_key(stack, uniq)
    first, second = _variable(stack, uniq, owner, "before", secret=True), _variable(stack, uniq, owner, "second")
    definition = definition_of(_READER, variables=[first])
    tool = await make_code_tool(stack, uniq, owner, definition)
    assert await _read(stack, tool, owner, first) == {first: "before"}

    await api_of(stack, owner).put(f"/api/variables/{first}", json={"value": "after"})
    assert await _read(stack, tool, owner, first) == {first: "after"}

    await edit(stack, owner, tool, definition={**definition, "variables": [second]})
    assert await _read(stack, tool, owner, second) == {second: "second"}
    assert await ask(stack, tool.served("refused"), owner.token, name=first) == {"refused": True}


# -- a variable the owner may not use --------------------------------------------------------------


@pytest.mark.parametrize("taken", ["unshared", "disabled", "deleted"])
async def test_a_variable_its_owner_may_not_use_fails_the_call_before_the_function_runs(
    stack: TaiStack, uniq: Callable[[str], str], taken: str
) -> None:
    holder, owner, sharee = [person_key(stack, uniq) for _ in range(3)]
    name = _variable(stack, uniq, holder, "held-value")
    await _share(stack, holder, name, owner)
    definition = definition_of(_READER, variables=[name])
    tool = await make_code_tool(stack, uniq, owner, definition, sharees=[sharee])
    assert await _read(stack, tool, sharee, name) == {name: "held-value"}

    holder_api = api_of(stack, holder)
    if taken == "unshared":
        await holder_api.post(f"/api/variables/{name}/unshare")
        reason = f"not {owner.owner_id}'s to use"
    elif taken == "disabled":
        await _disabled_while_shared(stack, holder, name)
        reason = "disabled"
    else:
        await holder_api.delete(f"/api/variables/{name}")
        reason = "does not exist (deleted)"

    for caller in (owner, sharee):
        refusal = await call_refusal(stack, tool.served("write"), caller.token, path="ran.txt")
        assert f"{tool.display_name} cannot read {name}: {reason}" in refusal
    await edit(stack, owner, tool, definition={**definition, "variables": []})
    assert await ask(stack, tool.served("exists"), owner.token, path="ran.txt") == {"exists": False}


# -- a change of owner -----------------------------------------------------------------------------


@pytest.mark.parametrize("move", [_transferred_while_shared, kept], ids=["transfer", "keep"])
async def test_a_moved_secret_fails_the_calls_that_read_it_until_its_new_owner_enters_a_value(
    stack: TaiStack, uniq: Callable[[str], str], move: Move
) -> None:
    former, owner = person_key(stack, uniq), person_key(stack, uniq)
    secret, plain = _variable(stack, uniq, former, "moved-secret", secret=True), _variable(stack, uniq, former, "plain")
    for name in (secret, plain):
        await _share(stack, former, name, owner)
    tool = await make_code_tool(stack, uniq, owner, definition_of(_READER, variables=[secret, plain]))
    assert await _read(stack, tool, owner, secret, plain) == {secret: "moved-secret", plain: "plain"}

    receiver = await move(stack, former, [("variables", secret), ("variables", plain)], person_key(stack, uniq))

    refusal = await call_refusal(stack, tool.served("read"), owner.token, names=[plain])
    assert f"{tool.display_name} cannot read {secret}: has no value" in refusal
    await api_of(stack, receiver).put(f"/api/variables/{secret}", json={"value": "entered"})
    assert await _read(stack, tool, owner, secret, plain) == {secret: "entered", plain: "plain"}


@pytest.mark.parametrize("move", [transferred, kept], ids=["transfer", "keep"])
async def test_a_moved_tool_reads_its_variables_with_its_new_owner_s_right(
    stack: TaiStack, uniq: Callable[[str], str], move: Move
) -> None:
    holder, former = person_key(stack, uniq), person_key(stack, uniq)
    name = _variable(stack, uniq, holder, "held-value")
    await _share(stack, holder, name, former)
    tool = await make_code_tool(stack, uniq, former, definition_of(_READER, variables=[name]))
    assert await _read(stack, tool, former, name) == {name: "held-value"}

    owner = await move(stack, former, [("connectors", tool.id)], person_key(stack, uniq))
    await connect(stack, tool, owner)

    entry = (await api_of(stack, owner).get(tool.path))["definition"]["variables"]
    assert [each["name"] for each in entry] == [name]
    refusal = await call_refusal(stack, tool.served("read"), owner.token, names=[name])
    owner_name = await display_name_of(stack.api(), owner.owner_id)
    assert f"{tool.display_name} cannot read {name}: not {owner_name}'s to use" in refusal
    await _share(stack, holder, name, owner)
    assert await _read(stack, tool, owner, name) == {name: "held-value"}


# -- what a variable costs -------------------------------------------------------------------------


async def test_a_call_is_timed_with_no_variable_one_and_ten(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    owner = person_key(stack, uniq)
    names = [_variable(stack, uniq, owner, "timed-value", secret=True) for _ in range(10)]
    acts = {}
    for label, named in (("no_variable", []), ("one_variable", names[:1]), ("ten_variables", names)):
        tool = await make_code_tool(stack, uniq, owner, definition_of(_READER, variables=named))
        # The first call starts the process; the figures are of the calls after it.
        await ask(stack, tool.served("read"), owner.token, names=named)
        acts[f"call_with_{label}"] = functools.partial(ask, stack, tool.served("read"), owner.token, names=named)
    record_figures(record_property, await medians_in_turns(acts, _TIMED_CALLS))
