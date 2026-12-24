"""Which doors of a made-up product a way leads into past the guard."""

from __future__ import annotations

from pathlib import Path

import pytest
from _tree_support import write_tree

from _whole_repo_checks.guarded_paths import unguarded_doors

_NAME = "tai42_guarded_sample"
_MODULE = """
from tai42_contract.app import tai42_app

def check(value): ...

def door_that_checks(store, value):
    check(value)
    store.write(value)

def door_checked_by_its_caller(store, value):
    async def send():
        store.write(value)
    return send

def caller(store, value):
    check(value)
    return door_checked_by_its_caller(store, value)

def door_with_two_callers(store, value):
    store.write(value)

def checked(store, value):
    check(value)
    door_with_two_callers(store, value)

def unchecked(store, value):
    later(door_with_two_callers, store, value)

def door_in_a_circle(store, value):
    store.write(value)
    turn(store, value)

def turn(store, value):
    door_in_a_circle(store, value)

def door_nothing_calls(store, value):
    store.write(value)

def door_in_a_table(store, value):
    store.write(value)

TABLE = {"door": door_in_a_table}

def checked_beside_a_table(store, value):
    check(value)
    door_in_a_table(store, value)

def unchecked_through_a_table(store, value, key):
    TABLE[key](store, value)

def door_behind_a_forwarder(store, value):
    store.write(value)

def forwarder(store, value):
    return door_behind_a_forwarder(store, value)

def checked_before_a_forwarder(store, value):
    check(value)
    forwarder(store, value)

def open_door_behind_a_forwarder(store, value):
    store.write(value)

def open_forwarder(store, value):
    return open_door_behind_a_forwarder(store, value)

def unchecked_before_a_forwarder(store, value):
    open_forwarder(store, value)

def door_given_its_checker(store, value, checker=None):
    run = checker or check
    run(value)
    store.write(value)

CHECKS = {"first": check}

def door_checked_by_a_table(store, value, key):
    CHECKS[key](value)
    store.write(value)

def door_checked_by_what_it_is_given(store, value, thing):
    thing.rule(value)
    store.write(value)

def door_checked_by_one_of_two(store, value, thing=None):
    run = thing.rule if thing else check
    run(value)
    store.write(value)

def door_with_a_caller_that_has_its_name(store, value):
    store.write(value)

def checked_with_its_name(store, value):
    check(value)
    door_with_a_caller_that_has_its_name(store, value)

def unchecked_with_its_name(store, names):
    wanted = [door_with_a_caller_that_has_its_name for door_with_a_caller_that_has_its_name in names]
    door_with_a_caller_that_has_its_name(store, wanted)

@tai42_app.lifecycle.on_startup
def door_a_registry_runs(store, value):
    store.write(value)

def checked_beside_a_registry(store, value):
    check(value)
    door_a_registry_runs(store, value)

@tai42_app.lifecycle.on_startup
def door_a_registry_runs_that_checks(store, value):
    check(value)
    store.write(value)

def checked_around_a_registry(store, value):
    check(value)
    @tai42_app.lifecycle.on_startup
    def nightly():
        store.write(value)

@tai42_app.lifecycle.on_startup
def registered_around_a_door(store, value):
    def send():
        store.write(value)
    return send

def checked_before_a_registered(store, value):
    check(value)
    registered_around_a_door(store, value)

class Writer:
    def door_of_each_kind(self, store, value):
        check(value)
    def write(self, store, value):
        self.door_of_each_kind(store, value)

class CheckedWriter:
    def checked(self, store, value):
        check(value)
        self.door_of_a_kind(store, value)
    def door_of_a_kind(self, store, value): ...

class Extending(Writer):
    def door_of_each_kind(self, store, value):
        store.write(value)

class CheckedExtending(CheckedWriter):
    def door_of_a_kind(self, store, value):
        store.write(value)

class Carrier:
    def rule(self, value):
        check(value)

class Open:
    def rule(self, value): ...
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.syspath_prepend(str(tmp_path / "plugins/one/src"))
    return write_tree(
        tmp_path,
        {
            "pyproject.toml": '[tool.uv.workspace]\nmembers = ["plugins/*"]\n',
            "plugins/one/pyproject.toml": "",
            f"plugins/one/src/{_NAME}/__init__.py": _MODULE,
        },
    )


def test_a_door_is_guarded_where_it_or_every_way_to_it_runs_the_guard(root: Path) -> None:
    doors = {
        "door_that_checks": True,
        "door_checked_by_its_caller.send": True,
        "door_with_two_callers": False,
        "door_in_a_circle": False,
        "door_nothing_calls": False,
        "door_in_a_table": False,
        "door_behind_a_forwarder": True,
        "open_door_behind_a_forwarder": False,
        "door_given_its_checker": False,
        "door_checked_by_a_table": False,
        "door_checked_by_what_it_is_given": False,
        "door_checked_by_one_of_two": False,
        "door_with_a_caller_that_has_its_name": False,
        "door_a_registry_runs": False,
        "door_a_registry_runs_that_checks": True,
        "checked_around_a_registry.nightly": False,
        "registered_around_a_door.send": False,
        "Extending.door_of_each_kind": False,
        "CheckedExtending.door_of_a_kind": True,
        "Carrier": True,
        "Open": False,
    }
    found = unguarded_doors(root, [f"{_NAME}.{door}" for door in doors], {f"{_NAME}.check"})
    assert found == {f"{_NAME}.{door}" for door, guarded in doors.items() if not guarded}


def test_a_guard_the_product_has_not_is_refused(root: Path) -> None:
    with pytest.raises(ValueError, match=r"no function of the product to guard a door: \['tai42_gone\.check'\]"):
        unguarded_doors(root, [f"{_NAME}.turn"], {"tai42_gone.check"})
