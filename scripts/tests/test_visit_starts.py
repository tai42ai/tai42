"""Which tool runs of a made-up product stand in the shared visit."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.source_calls import product_calls
from _whole_repo_checks.visit_starts import calls_outside_a_visit

_NAME = "tai42_visit_sample"
_JOBS = """
import logging

logger = logging.getLogger(__name__)

async def begin(app, extras):
    return await app.run_tool("o")

def on_startup(function): ...

@on_startup
async def nightly(app):
    return await app.run_tool("p")

async def shared(app): ...
"""
_MODULE = """
from collections.abc import Awaitable, Callable
from typing import Any

from tai42_contract.interactions import ToolHandOver
from tai42_skeleton.interactions.visit import visit

from . import jobs
from .jobs import shared as shared_name

async def by_lambda(app):
    return await visit(start=lambda extras: app.run_tool("a"))

async def by_local_function(app):
    async def begin(extras):
        return await app.run_tool("b")
    return await visit(start=begin)

def made(app):
    async def begin(extras):
        return await app.run_tool("c")
    return begin

async def by_a_name(app):
    begin = made(app)
    return ToolHandOver(start=begin)

async def called(app):
    return await app.run_tool("d")

async def by_a_called_function(app):
    return await visit(start=lambda extras: called(app))

async def beside(app):
    async def begin(extras): ...
    await visit(start=begin)
    return await app.run_tool("e")

async def alone(app):
    return await app.run_tool("f")

async def shared(app):
    return await app.run_tool("g")

async def shared_step(app):
    return await shared(app)

async def by_a_shared_function(app):
    return await visit(start=lambda extras: shared_step(app))

async def background(app):
    await shared_step(app)

async def on_a_schedule(app, scheduler):
    scheduler.every_hour(shared_step, app)

async def given_and_called(app):
    async def begin(extras):
        return await app.run_tool("h")
    await visit(start=begin)
    await begin({})

async def awaited_first(app):
    found = await app.run_tool("i")
    return await visit(start=lambda extras: called(found))

async def stop(process):
    process.shared()

class Door:
    async def _begin(self, extras):
        return await self.app.run_tool("j")

    async def _begin_again(self, extras):
        return await self.app.run_tool("k")

    async def by_a_method(self):
        return await visit(start=self._begin)

    async def by_a_method_it_also_calls(self):
        await visit(start=self._begin_again)
        await self._begin_again({})

class Another:
    async def _begin(self, extras): ...

    async def drive(self):
        await self._begin({})

class Based[T]:
    async def _open(self, extras):
        return await self.app.run_tool("n")

    async def by_its_own_method(self):
        return await visit(start=self._open)

class Extending(Based[int]):
    async def by_an_inherited_method(self):
        await self._open({})

async def by_a_function_around_it(app):
    async def begin(extras):
        return await app.run_tool("l")
    async def drive():
        return await visit(start=begin)
    return await drive()

async def by_a_name_around_it(app):
    begin = made_apart(app)
    async def drive():
        return await visit(start=begin)
    return await drive()

def made_apart(app):
    async def begin(extras):
        return await app.run_tool("m")
    return begin

async def by_a_module(app):
    return await visit(start=lambda extras: jobs.begin(app, extras))

class Drawn:
    async def by_a_method_each_kind_writes(self):
        return await visit(start=self._draw)

    async def _draw(self, extras): ...

class Round(Drawn):
    async def _draw(self, extras):
        return await self.app.run_tool("q")

async def by_an_annotated_name(app):
    begin: Callable[[Any], Awaitable[Any]] = lambda extras: app.run_tool("r")
    return await visit(start=begin)

async def by_an_annotated_function(app):
    async def begin(extras):
        return await app.run_tool("s")
    start: Any = begin
    return await visit(start=start)

_TABLE = {"shared": shared_step}

async def through_a_table(app, key):
    await _TABLE[key](app)

async def through_a_loop(app):
    for _name, run_pass in (("shared", shared_step),):
        await run_pass(app)

async def through_an_alias(app):
    run = shared_step
    await run(app)

async def through_a_made_function(app):
    run = made(app)
    await run({})

async def beside_a_namesake(app):
    await shared_name(app)
"""


def _product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, modules: dict[str, str]) -> Path:
    """A tree of one plugin with ``modules``, path to source, ready to be imported."""
    monkeypatch.syspath_prepend(str(tmp_path / "plugins/one/src"))
    return write_tree(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers = ["plugins/*"]\n',
            "plugins/one/pyproject.toml": "",
            **{f"plugins/one/src/{path}": source for path, source in modules.items()},
        },
    )


def test_a_run_is_inside_only_where_every_way_to_it_starts_in_a_visit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _product(tmp_path, monkeypatch, {f"{_NAME}/__init__.py": _MODULE, f"{_NAME}/jobs.py": _JOBS})
    runs = [call for call in product_calls(root) if call.name == "run_tool"]
    assert len(runs) == 19
    outside = calls_outside_a_visit(root, runs)
    assert [way.call.door.removeprefix(f"{_NAME}.") for way in outside] == [
        "beside",
        "alone",
        "background",
        "on_a_schedule",
        "given_and_called",
        "awaited_first",
        "Door.by_a_method_it_also_calls",
        "Extending.by_an_inherited_method",
        "through_a_table",
        "through_a_loop",
        "through_an_alias",
        "through_a_made_function",
        "jobs.nightly",
    ]
    what = {way.call.door.removeprefix(f"{_NAME}."): way.what for way in outside}
    assert what["alone"] == "runs a tool outside the shared visit"
    [shared] = [run for run in runs if run.door == f"{_NAME}.shared"]
    assert what["background"] == f"leads to the tool run at {shared.place} outside the shared visit"


_FORWARDING = """
from tai42_contract.app import tai42_app
from tai42_skeleton.interactions.visit import visit

async def handle(app):
    found = await app.find()
    return await app.run_tool(found)

async def started(app):
    return await visit(start=lambda extras: handle(app))

class Facet:
    async def handled(self, app):
        '''Only hands the call on.'''
        from . import handle
        return await handle(app)

    async def run_tool(self, name):
        return await self._binding.run_tool(name)

async def by_the_facet(app):
    await app.facet.handled(app)

async def by_the_facet_in_a_start(app):
    return await visit(start=lambda extras: app.facet.handled(app))

async def called_by_nothing(app):
    return await handle(app)

@tai42_app.lifecycle.on_startup
async def registered(app):
    return await handle(app)

async def beside_its_registry(app):
    await registered(app)

async def first(app):
    return await handle(app)

async def second(app):
    return await first(app)

async def through_both(app):
    await second(app)

async def with_a_check(app):
    app.check()
    return await handle(app)

async def one_door(app):
    await app.tools.run_tool("a")

async def another_door(app):
    await app.tools.run_tool("b")
"""


def test_a_function_that_only_hands_a_call_on_is_a_step_of_its_callers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "tai42_forwarding_sample"
    root = _product(tmp_path, monkeypatch, {f"{name}/__init__.py": _FORWARDING})
    runs = [call for call in product_calls(root) if call.name == "run_tool"]
    outside = calls_outside_a_visit(root, runs)
    assert [way.call.door.removeprefix(f"{name}.") for way in outside] == [
        "by_the_facet",
        "called_by_nothing",
        "registered",
        "through_both",
        "with_a_check",
        "one_door",
        "another_door",
    ]
    assert [way.call.door.removeprefix(f"{name}.") for way in outside if way.what.startswith("runs a tool")] == [
        "one_door",
        "another_door",
    ]


_PAST_A_START = """
from tai42_contract.app import tai42_app
from tai42_skeleton.interactions.visit import visit

async def begin(app):
    return await app.run_tool("a")

async def in_a_start(app):
    return await visit(start=lambda extras: begin(app))

async def beside_a_comprehension(app, names):
    wanted = [begin for begin in names]
    return await begin(wanted)

async def beside_a_lambda(app, names):
    names.sort(key=lambda begin: begin.at)
    return await begin(app)

def beside_a_parameter(app, pool):
    begin = lambda extras: app.run_tool("b")
    pool.submit(begin)
    async def drive(begin):
        return await visit(start=begin)
    return drive

START = lambda extras: tai42_app.tools.run_tool("c")

async def by_a_name_of_the_module():
    return await visit(start=START)

@tai42_app.lifecycle.on_startup
async def registered(app):
    return await app.run_tool("d")

async def in_a_start_of_a_registered(app):
    return await visit(start=lambda extras: registered(app))

async def holds_a_registered(app):
    @tai42_app.lifecycle.on_startup
    async def nightly():
        return await app.run_tool("e")

async def in_a_start_of_its_holder(app):
    return await visit(start=lambda extras: holds_a_registered(app))

@tai42_app.lifecycle.on_startup
async def registered_with_a_visit(app):
    return await visit(start=lambda extras: app.run_tool("f"))

def makes_one_that_repeats(app):
    async def repeat(extras):
        await app.run_tool("g")
        return await repeat(extras)
    return repeat

async def in_a_start_that_repeats(app):
    return await visit(start=makes_one_that_repeats(app))

async def past_one_that_repeats(app):
    run = makes_one_that_repeats(app)
    await run({})

async def starts_and_returns(app):
    async def run(extras):
        return await app.run_tool("h")
    await visit(start=run)
    return run

async def past_one_that_was_started(app):
    run = await starts_and_returns(app)
    await run({})

async def starts_and_returns_the_visit(app):
    async def run(extras):
        return await app.run_tool("i")
    return await visit(start=run)

async def past_a_visit(app):
    app.check()
    await starts_and_returns_the_visit(app)

def picks_one(app, first):
    async def run(extras):
        return await app.run_tool("j")
    async def run_again(extras):
        return await app.run_tool("k")
    picked = run if first else run_again
    return picked

async def in_a_start_of_one_picked(app):
    return await visit(start=picks_one(app, True))

async def past_one_picked(app):
    run = picks_one(app, False)
    await run({})
"""


def test_a_start_covers_what_is_led_to_through_it_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    name = "tai42_past_a_start_sample"
    root = _product(tmp_path, monkeypatch, {f"{name}/__init__.py": _PAST_A_START})
    runs = [call for call in product_calls(root) if call.name == "run_tool"]
    assert len(runs) == 11
    assert [way.call.door.removeprefix(f"{name}.") for way in calls_outside_a_visit(root, runs)] == [
        "beside_a_comprehension",
        "beside_a_lambda",
        "beside_a_parameter",
        "registered",
        "holds_a_registered.nightly",
        "past_one_that_repeats",
        "past_one_that_was_started",
        "past_one_picked",
    ]


def test_a_tree_with_no_visit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "def alone(app):\n    app.run_tool()\n"
    root = _product(tmp_path, monkeypatch, {"tai42_visitless_sample/__init__.py": source})
    with pytest.raises(ValueError, match="no call of tai42_skeleton"):
        calls_outside_a_visit(root, product_calls(root))
