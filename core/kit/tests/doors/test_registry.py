"""The door registry: per-generation declarations, held once when equal, refused when they differ."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from tai42_contract.doors import DoorConflictError, DoorDeclaration, UndeclaredDoorError

from tai42_kit import doors
from tai42_kit.doors import registry as door_registry


def _door(name: str = "api:presets", **overrides: object) -> DoorDeclaration:
    fields: dict[str, object] = {
        "name": name,
        "identity": "caller",
        "thread": "none",
        "owner": "probe.module",
    }
    fields.update(overrides)
    return DoorDeclaration.model_validate(fields)


@pytest.fixture(autouse=True)
def _isolated_registry() -> Iterator[None]:
    with doors.registrations_fresh():
        yield


def test_a_registered_declaration_is_looked_up_by_name() -> None:
    declaration = _door()
    doors.register_door(declaration)
    assert doors.lookup_door("api:presets") is declaration
    assert doors.declared_doors() == [declaration]


def test_an_equal_declaration_registered_twice_is_held_once() -> None:
    doors.register_door(_door())
    doors.register_door(_door())
    assert doors.declared_doors() == [_door()]


def test_a_different_declaration_under_a_held_name_is_refused() -> None:
    doors.register_door(_door())
    with pytest.raises(DoorConflictError, match="'api:presets'"):
        doors.register_door(_door(owner="other.module"))
    assert doors.lookup_door("api:presets") == _door()


def test_an_undeclared_name_is_refused() -> None:
    with pytest.raises(UndeclaredDoorError, match="'nope'"):
        doors.lookup_door("nope")


def test_a_lookup_touches_no_store() -> None:
    # The registry holds a plain dict per generation; a lookup reads it and nothing else.
    doors.register_door(_door())
    committed = door_registry._DOORS.committed()  # pyright: ignore[reportPrivateUsage]
    assert type(committed) is dict
    assert doors.lookup_door("api:presets") is committed["api:presets"]


def test_a_rebuild_declares_every_door_again_and_a_dropped_door_leaves() -> None:
    doors.register_door(_door("api:presets"))
    doors.register_door(_door("plugin:acme/relay"))
    doors.begin_staging()
    doors.register_door(_door("api:presets"))
    # The committed generation keeps serving while the build stages.
    assert doors.lookup_door("plugin:acme/relay") == _door("plugin:acme/relay")
    assert doors.lookup_door_staged("api:presets") == _door("api:presets")
    with pytest.raises(UndeclaredDoorError):
        doors.lookup_door_staged("plugin:acme/relay")
    doors.commit_staging()
    assert [declaration.name for declaration in doors.declared_doors()] == ["api:presets"]


def test_a_failed_build_leaves_the_promoted_generation_as_it_was() -> None:
    doors.register_door(_door("api:presets"))
    doors.begin_staging()
    doors.register_door(_door("plugin:acme/relay"))
    doors.abort_staging()
    assert [declaration.name for declaration in doors.declared_doors()] == ["api:presets"]


def _door_names() -> list[str]:
    return [declaration.name for declaration in doors.declared_doors()]


def test_registrations_kept_drops_a_door_registered_in_the_block_and_gives_entry_back() -> None:
    doors.register_door(_door("api:presets"))

    with doors.registrations_kept():
        doors.register_door(_door("plugin:acme/relay"))
        assert _door_names() == ["api:presets", "plugin:acme/relay"]

    assert _door_names() == ["api:presets"]


def test_registrations_fresh_runs_the_block_on_no_door_and_no_staging_and_gives_entry_back() -> None:
    doors.register_door(_door("api:presets"))
    doors.begin_staging()
    doors.register_door(_door("plugin:acme/relay"))

    with doors.registrations_fresh():
        assert _door_names() == []
        with pytest.raises(UndeclaredDoorError):
            doors.lookup_door_staged("plugin:acme/relay")
        doors.register_door(_door("plugin:acme/inside"))

    assert doors.lookup_door_staged("plugin:acme/relay") == _door("plugin:acme/relay")
    doors.abort_staging()
    assert _door_names() == ["api:presets"]
