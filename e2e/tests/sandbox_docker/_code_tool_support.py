"""A code tool as a case makes it, connects it and calls it, and the figures a case keeps of what one costs."""

from __future__ import annotations

import statistics
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from textwrap import dedent
from typing import Any

from tai42_e2e.connections import start_connect
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.seeding import SeededKey
from tai42_e2e.stack import TaiStack
from tai42_e2e.timing import timed
from tai42_e2e.tool_calls import BIND_DEADLINE, wait_served
from tai42_e2e.waiting import wait_for_async

from ._command_support import api_of, command_body, make_connector

CODE_TOOL_TYPE = "code-python"

#: Answers what it is given.
ECHO = """
def echo(text: str) -> dict[str, str]:
    return {"text": text}
"""

#: A package of one small wheel at two versions, which nothing the program itself runs on brings.
PACKAGE = "iniconfig"
PACKAGE_VERSIONS = ("2.0.0", "2.1.0")

#: Answers the version of it the code runs with.
PACKAGE_CODE = f"""
import {PACKAGE}
from importlib.metadata import version as installed


def version() -> dict[str, str]:
    return {{"version": installed({PACKAGE}.__name__)}}
"""


@dataclass(frozen=True)
class CodeTool:
    """A code tool that stands: its connector's id and name, and its functions as its save listed them."""

    id: str
    name: str
    functions: tuple[str, ...]

    @property
    def path(self) -> str:
        """The route of the tool's connector."""
        return f"/api/connectors/{self.id}"

    @property
    def display_name(self) -> str:
        """The name :func:`code_body` gives it."""
        return f"Server {self.name}"

    def served(self, function: str) -> str:
        """The name ``function`` is called by."""
        return f"{self.name}__{function}"


def definition_of(code: str, **fields: Any) -> dict[str, Any]:
    """The definition whose module is ``code``, its first line the line after the opening quotes."""
    return {"code": dedent(code).removeprefix("\n"), **fields}


def code_body(name: str, definition: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """The body that makes the code tool ``name``."""
    return command_body(name, type=CODE_TOOL_TYPE, definition=definition, **fields)


async def connect(stack: TaiStack, tool: CodeTool, *people: SeededKey) -> None:
    """Connect each of ``people`` to ``tool`` and wait until every replica serves them its functions."""
    for person in people:
        await start_connect(api_of(stack, person), tool.id, way="connect")
        for function in tool.functions:
            await wait_served(stack, tool.served(function), token=person.token)


async def make_code_tool(
    stack: TaiStack,
    uniq: Callable[[str], str],
    owner: SeededKey,
    definition: dict[str, Any],
    *,
    sharees: Sequence[SeededKey] = (),
    **fields: Any,
) -> CodeTool:
    """A code tool of ``owner``'s shared with ``sharees``, each of them and its owner connected to it."""
    name, api = uniq("code"), api_of(stack, owner)
    if sharees:
        fields["with"] = [sharee.owner_id for sharee in sharees]
    connector = await make_connector(api, code_body(name, definition, **fields))
    listed = (await api.get(f"/api/connectors/{connector}"))["tools"]
    tool = CodeTool(connector, name, tuple(each["name"] for each in listed))
    await connect(stack, tool, owner, *sharees)
    return tool


async def edit(stack: TaiStack, owner: SeededKey, tool: CodeTool, **fields: Any) -> dict[str, Any]:
    """``owner``'s edit of ``tool`` setting ``fields``, which ends no connection; the connector after it."""
    edited = await api_of(stack, owner).put(tool.path, json=fields)
    assert edited["revoked_connections"] == 0, edited
    return edited["connector"]


async def make_preset(stack: TaiStack, person: SeededKey, name: str, tool: str) -> None:
    """``person``'s preset ``name``, which calls ``tool`` with nothing fixed."""
    body = {"name": name, "base_tool": tool, "description": "a saved call", "fixed_kwargs": {}}
    await api_of(stack, person).post("/api/presets", json=body)
    await wait_served(stack, name, token=person.token)


async def preset_reads(stack: TaiStack, person: SeededKey, name: str, reason: str | None) -> None:
    """Wait until every replica reads ``person``'s preset ``name`` as unusable for ``reason``, ``None`` as usable."""
    for port in (stack.port_a, stack.port_b):
        api = person.api(stack.base_url(port))

        async def reads(api: ApiClient = api) -> bool:
            view = await api.get(f"/api/presets/{name}")
            return (view["conflicted"], view["conflicted_reason"]) == (reason is not None, reason)

        await wait_for_async(
            reads, deadline=BIND_DEADLINE, message=f"port {port} never read the preset {name} with {reason!r}"
        )


async def medians_in_turns(acts: Mapping[str, Callable[[], Awaitable[object]]], turns: int) -> dict[str, float]:
    """The median milliseconds of each of ``acts`` over ``turns``.

    The acts take turns, so what else the host does weighs on all alike.
    """
    figures: dict[str, list[float]] = {name: [] for name in acts}
    for _ in range(turns):
        for name, act in acts.items():
            _answer, milliseconds = await timed(act())
            figures[name].append(milliseconds)
    return {name: round(statistics.median(taken), 1) for name, taken in figures.items()}


def record_figures(record_property: Callable[[str, object], None], figures: Mapping[str, float]) -> None:
    """Keep each of ``figures`` as a property of the case in the run's report."""
    for name, milliseconds in figures.items():
        record_property(f"{name}_ms", milliseconds)
