"""A code tool's save, a create or an edit, on the real docker provider with the published command image:

- the type is offered with its fields and its two lines;
- a field is refused before anything starts, and a save whose code does not start writes nothing;
- where the deployment runs no command server, a save that starts the code is refused and every other edit lands;
- a save is timed with and without a package beside a server by command's first connect, each figure a property of the
  case in the run's report.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from tai42_e2e.booting import boot_stack
from tai42_e2e.connections import connector_directory, start_connect
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.manifests import CHANNEL_CONNECTOR, KEYED_CONNECTOR
from tai42_e2e.principals import create_principal, disable_principal
from tai42_e2e.seeded_records import seed_variable
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach
from tai42_e2e.topology import Infra

from ._code_tool_support import (
    CODE_TOOL_TYPE,
    ECHO,
    PACKAGE,
    PACKAGE_CODE,
    PACKAGE_VERSIONS,
    code_body,
    definition_of,
    make_code_tool,
    medians_in_turns,
    record_figures,
)
from ._command_support import (
    NO_COMMAND_IMAGE,
    NOT_ISOLATED,
    api_of,
    ask,
    booted_docker_command_stack,
    command_body,
    host_command_stack,
    imageless_command_stack,
    make_connector,
    sandbox_of,
    stack_resources,
)

pytestmark = [
    pytest.mark.needs(
        "kind:connectors", "kind:identity", "mutable", "store", "topology:replicas", "process", "helper:docker-engine"
    ),
    pytest.mark.timeout(900),
]

_NO_TOOL = "tool.py defines no tool: a tool is a top-level function whose name does not start with _"

#: How many people's saves each figure is the median of.
_TIMED_SAVES = 3


# -- fixtures --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    yield from booted_docker_command_stack(infra, tmp_path_factory.mktemp("code-saves"))


@pytest.fixture(scope="module")
def host_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    root = tmp_path_factory.mktemp("code-host")
    yield from boot_stack(infra, root, host_command_stack, resource_kwargs=stack_resources(), seed_auth=True)


@pytest.fixture(scope="module")
def imageless_stack(infra: Infra, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TaiStack]:
    root = tmp_path_factory.mktemp("code-imageless")
    yield from boot_stack(infra, root, imageless_command_stack, resource_kwargs=stack_resources(), seed_auth=True)


# -- helpers ---------------------------------------------------------------------------------------


async def _refused_create(api: ApiClient, body: dict[str, Any]) -> tuple[int, str]:
    return await refusal_of(api, "POST", "/api/connectors", json=body)


# -- the type --------------------------------------------------------------------------------------


async def test_the_type_is_offered_with_its_fields_and_its_lines_name_its_owner(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, sharee = person_key(stack, uniq), person_key(stack, uniq)
    api = api_of(stack, owner)
    types = {each["id"]: each for each in (await api.get("/api/connectors"))["types"]}
    offered = types[CODE_TOOL_TYPE]
    assert (offered["label"], offered["launch"], offered["unavailable_reason"]) == (
        "Code tool (Python)",
        "sandbox",
        None,
    )
    assert (offered["session"], offered["listing"], offered["runs_as"]) == ("owner", "write", "optional")
    assert offered["credential"]["kinds"] == ["none"]
    fields = [(each["field"], each["kind"], each["required"], each["starts"]) for each in offered["definition"]]
    assert fields == [
        ("code", "code", True, True),
        ("packages", "lines", False, True),
        ("connections", "connectors", False, True),
        ("variables", "variables", False, False),
    ]

    # The type's own example is a tool.
    example = {"code": offered["definition"][0]["example"]}
    tool = await make_code_tool(stack, uniq, owner, example, sharees=[sharee])
    assert await ask(stack, tool.served("word_count"), sharee.token, text="one two three") == {"words": 3}
    lines = (await api_of(stack, sharee).get(tool.path))["lines"]
    assert lines["about"].startswith(f"Runs in {owner.owner_id}'s sandbox, whoever calls it, "), lines
    assert lines["connect"].startswith(f"This tool is {owner.owner_id}'s code. "), lines


# -- what a save refuses ---------------------------------------------------------------------------


async def test_a_refused_field_starts_nothing_at_the_create_and_changes_nothing_at_the_edit(
    stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    owner, other = person_key(stack, uniq), person_key(stack, uniq)
    api = api_of(stack, owner)
    foreign = await make_connector(api_of(stack, other), command_body(uniq("foreign")))
    variable, name = uniq("foreign").upper(), uniq("code")
    seed_variable(stack, variable, "theirs", owner=other.owner_id)
    code = definition_of(ECHO)
    channel = (await connector_directory(api))[CHANNEL_CONNECTOR]["display_name"]
    refused: list[tuple[dict[str, Any], str]] = [
        ({"definition": {}}, "connector {name}: code is required"),
        ({"definition": {**code, "image": "x"}}, f"connector {{name}}: image is not a field of type {CODE_TOOL_TYPE}"),
        (
            {"definition": {**code, "packages": [f"{PACKAGE}>=2"]}},
            f"connector {{name}}: package {PACKAGE}>=2 must be pinned as name==version",
        ),
        ({"definition": {**code, "connections": [foreign]}}, out_of_reach("connector", foreign)),
        (
            {"definition": {**code, "connections": [CHANNEL_CONNECTOR]}},
            f"connections: {channel} holds several accounts per person and cannot be used by code",
        ),
        ({"definition": {**code, "variables": [variable]}}, out_of_reach("variable", variable)),
        ({"runs_as": other.key_id}, "runs_as names a key the owner does not hold"),
        (
            {"credential": {"kind": "form", "fields": [{"name": "KEY", "label": "Key"}]}},
            f"connector {{name}}: credential kind form is not one of {CODE_TOOL_TYPE}'s kinds: none",
        ),
    ]
    for fields, text in refused:
        body = {**code_body(name, code), **fields}
        assert await _refused_create(api, body) == (400, text.format(name=name)), fields
    assert await sandbox_of(owner.owner_id) is None
    assert name not in {view["name"] for view in (await connector_directory(api)).values()}

    tool = await make_code_tool(stack, uniq, owner, code)
    stored = await api.get(tool.path)
    for fields, text in refused:
        assert await refusal_of(api, "PUT", tool.path, json=fields) == (400, text.format(name=tool.name)), fields
    assert await api.get(tool.path) == stored


@pytest.mark.parametrize(
    ("definition", "cause"),
    [
        ({"code": "def broken(:\n"}, r"SyntaxError: .*\(tool\.py, line 1\)"),
        ({"code": "import not_listed\n"}, r"ModuleNotFoundError: No module named 'not_listed' \(tool\.py line 1\)"),
        ({"code": "\nraise ValueError('no server here')\n"}, r"ValueError: no server here \(tool\.py line 2\)"),
        ({"code": "from textwrap import dedent\n\n\ndef _own() -> None: ...\n"}, re.escape(_NO_TOOL)),
        (
            {"code": "def several(*names: str) -> None: ...\n"},
            r"ValueError: Functions with \*args are not supported .*",
        ),
        (
            {**definition_of(ECHO), "packages": [f"{PACKAGE}==0.0.0.1"]},
            rf"uv lock --script tai42_code_tool\.py exited with status \d+: .*{PACKAGE}==0\.0\.0\.1.*",
        ),
    ],
    ids=["syntax", "unlisted-import", "top-level", "no-tool", "unservable", "no-such-package"],
)
async def test_a_save_whose_code_does_not_start_says_why_and_writes_nothing(
    stack: TaiStack, uniq: Callable[[str], str], definition: dict[str, Any], cause: str
) -> None:
    owner = person_key(stack, uniq)
    api, name = api_of(stack, owner), uniq("code")

    status, error = await _refused_create(api, code_body(name, definition))

    assert status == 400, error
    assert re.fullmatch(f"Server {name} did not start: {cause}", error, re.DOTALL), error
    assert name not in {view["name"] for view in (await connector_directory(api)).values()}

    tool = await make_code_tool(stack, uniq, owner, definition_of(ECHO))
    stored = await api.get(tool.path)
    status, error = await refusal_of(api, "PUT", tool.path, json={"definition": definition})
    assert status == 400, error
    assert re.fullmatch(f"{tool.display_name} did not start: {cause}", error, re.DOTALL), error
    assert await api.get(tool.path) == stored
    assert await ask(stack, tool.served("echo"), owner.token, text="still") == {"text": "still"}


# -- a deployment that offers no command server ----------------------------------------------------


async def test_a_deployment_naming_no_command_image_refuses_a_code_tool(
    imageless_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root = imageless_stack.api()
    types = {each["id"]: each["unavailable_reason"] for each in (await root.get("/api/connectors"))["types"]}
    assert types[CODE_TOOL_TYPE] == NO_COMMAND_IMAGE
    assert await _refused_create(root, code_body(uniq("code"), definition_of(ECHO))) == (400, NO_COMMAND_IMAGE)


async def test_where_no_command_server_is_offered_an_edit_that_starts_the_code_is_refused_and_every_other_lands(
    host_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, variable = host_stack.api(), uniq("var").upper()
    await root.post("/api/variables", json={"name": variable, "value": "kept"})
    definition = definition_of(ECHO)
    path = f"/api/connectors/{await make_connector(root, code_body(uniq('code'), definition))}"
    second, _ = await create_principal(root, uniq, kind="human")
    try:
        assert await _refused_create(root, code_body(uniq("code"), definition)) == (400, NOT_ISOLATED)
        for starting in (
            {"code": f"{definition['code']}\n"},
            {"packages": [f"{PACKAGE}=={PACKAGE_VERSIONS[0]}"]},
            {"connections": [KEYED_CONNECTOR]},
        ):
            body = {"definition": {**definition, **starting}}
            assert await refusal_of(root, "PUT", path, json=body) == (400, NOT_ISOLATED), starting
        for fields in (
            {"description": "Echoes a text."},
            {"name": uniq("renamed")},
            {"definition": {**definition, "variables": [variable]}},
        ):
            await root.put(path, json=fields)
    finally:
        await disable_principal(root, second)
    await root.put(path, json={"definition": {**definition, "code": f"{definition['code']}\n"}})


# -- what it costs ---------------------------------------------------------------------------------


async def test_a_save_is_timed_with_and_without_a_package_beside_a_command_server_s_first_connect(
    stack: TaiStack, uniq: Callable[[str], str], record_property: Callable[[str, object], None]
) -> None:
    commands = []
    for _ in range(_TIMED_SAVES):
        person = person_key(stack, uniq)
        commands.append((person, await make_connector(api_of(stack, person), command_body(uniq("cmd")))))

    # Each act is the first of a person's, so each starts a sandbox of its own.
    def save(definition: dict[str, Any]) -> Awaitable[object]:
        return make_connector(api_of(stack, person_key(stack, uniq)), code_body(uniq("code"), definition))

    def first_connect() -> Awaitable[object]:
        person, connector = commands.pop()
        return start_connect(api_of(stack, person), connector, way="connect")

    acts: dict[str, Callable[[], Awaitable[object]]] = {
        "save": functools.partial(save, definition_of(ECHO)),
        "save_with_a_package": functools.partial(
            save, definition_of(PACKAGE_CODE, packages=[f"{PACKAGE}=={PACKAGE_VERSIONS[0]}"])
        ),
        "command_first_connect": first_connect,
    }
    record_figures(record_property, await medians_in_turns(acts, _TIMED_SAVES))
