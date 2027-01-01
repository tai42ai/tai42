"""The ownership registry and the ``app.ownership`` facet over it."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from types import SimpleNamespace
from typing import ClassVar

import pytest
from tai42_contract.connectors.models import CONNECTION_KIND
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND
from tai42_contract.ownership import (
    SHARED_CONNECTION_KIND_KEY,
    ExistenceQuery,
    KeySharesWithEveryoneError,
    KindNoun,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnedRecordRow,
    OwnerRewrite,
    OwnershipAct,
    OwnershipLevel,
    RecordOutOfReachError,
)
from tai42_contract.publications import PUBLICATION_KIND
from tai42_contract.sandbox_profiles import SANDBOX_PROFILE_KIND
from tai42_contract.sessions import SESSION_KIND
from tai42_contract.states.ownership import JQ_LIBRARY_FILE_KIND, STATE_KIND, STATE_TEMPLATE_KIND
from tai42_contract.variables import VARIABLE_KIND

from tai42_skeleton.access_control.settings import AccessControlSettings
from tai42_skeleton.app import platform_owned_kinds
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.ownership import check as check_module
from tai42_skeleton.ownership.registry import OwnershipRegistry

from .._fakes.caller_identity import bound_caller_identity

WIDGETS = OwnedKind(
    level=OwnershipLevel.TEAM, key="widgets", feature="widgets", noun=KindNoun(one="widget", many="widgets")
)
GADGETS = OwnedKind(
    level=OwnershipLevel.TEAM, key="gadgets", feature="gadgets", noun=KindNoun(one="gadget", many="gadgets")
)


class Widget(OwnedRecord):
    ownership_kind: ClassVar[OwnedKind] = WIDGETS


async def _rows(_: object) -> Sequence[OwnedRecordRow]:
    return []


async def _rewrite(_: OwnerRewrite, _record: OwnedRecord) -> None:
    return None


async def _write_enabled(_name: str, _record: OwnedRecord, _enabled: bool) -> None:
    return None


async def _existence(_: ExistenceQuery) -> Sequence[OwnedRecordRow]:
    return []


async def _records_named(_: Collection[str]) -> Sequence[tuple[str, OwnedRecord]]:
    return []


def _registration(kind: OwnedKind) -> OwnedKindRegistration:
    return OwnedKindRegistration(
        kind=kind,
        list_by_owner=_rows,
        list_for_existence=_existence,
        rewrite_owner=_rewrite,
        write_enabled=_write_enabled,
        records_named=_records_named,
    )


def test_the_registry_answers_each_kind_by_its_key_in_key_order():
    registry = OwnershipRegistry()
    widgets, gadgets = _registration(WIDGETS), _registration(GADGETS)
    registry.register(widgets)
    registry.register(gadgets)

    assert registry.get("widgets") is widgets
    assert registry.registrations() == [gadgets, widgets]


def test_a_key_registered_twice_is_refused():
    registry = OwnershipRegistry()
    registry.register(_registration(WIDGETS))

    with pytest.raises(ValueError, match="owned kind 'widgets' is already registered"):
        registry.register(_registration(WIDGETS))


def test_an_unknown_key_raises_naming_the_registered_ones():
    registry = OwnershipRegistry()
    registry.register(_registration(GADGETS))

    with pytest.raises(KeyError, match=r"unknown owned kind 'widgets' \(registered: \['gadgets'\]\)"):
        registry.get("widgets")


def test_a_reset_empties_the_registry():
    registry = OwnershipRegistry()
    registry.register(_registration(WIDGETS))
    registry.reset()

    assert registry.registrations() == []


async def test_the_facet_checks_a_registered_kind_through_the_one_check(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    app = TaiMCP(name="ownership-facet")
    app.ownership.register(_registration(WIDGETS))

    with bound_caller_identity("alice"):
        await app.ownership.check(Widget(owner="alice"), OwnershipAct.EDIT, name="w1")
    with bound_caller_identity("bob"), pytest.raises(RecordOutOfReachError):
        await app.ownership.check(Widget(owner="alice"), OwnershipAct.EDIT, name="w1")


async def test_the_facet_checks_a_sharing_through_the_one_check(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(check_module, "access_control_settings", lambda: AccessControlSettings(enable=True))
    app = TaiMCP(name="ownership-facet")

    with bound_caller_identity("k-1", owner="alice"), pytest.raises(KeySharesWithEveryoneError):
        await app.ownership.check_share_with("*")


async def test_the_facet_refuses_a_kind_never_registered():
    app = TaiMCP(name="ownership-facet")

    with pytest.raises(KeyError, match="unknown owned kind 'widgets'"):
        await app.ownership.check(Widget(owner="alice"), OwnershipAct.READ, name="w1")
    with pytest.raises(KeyError, match="unknown owned kind 'widgets'"):
        app.ownership.registration("widgets")


def test_the_facet_answers_a_registered_kind_s_registration():
    app = TaiMCP(name="ownership-facet")
    widgets = _registration(WIDGETS)
    app.ownership.register(widgets)

    assert app.ownership.registration("widgets") is widgets


def test_the_facet_answers_every_registration_in_key_order():
    app = TaiMCP(name="ownership-facet")
    widgets, gadgets = _registration(WIDGETS), _registration(GADGETS)
    app.ownership.register(widgets)
    app.ownership.register(gadgets)

    assert app.ownership.registrations() == [gadgets, widgets]


def test_the_platform_registers_its_own_kinds(monkeypatch: pytest.MonkeyPatch):
    app = TaiMCP(name="ownership-facet")
    monkeypatch.setattr(platform_owned_kinds, "tai42_app", SimpleNamespace(ownership=app.ownership))

    platform_owned_kinds.register_platform_owned_kinds()

    assert app.ownership.registration(SHARED_CONNECTION_KIND_KEY).kind is CONNECTION_KIND
    assert app.ownership.registration(CUSTOM_CONNECTOR_KIND.key).kind is CUSTOM_CONNECTOR_KIND
    assert app.ownership.registration(SESSION_KIND.key).kind is SESSION_KIND
    assert app.ownership.registration(SANDBOX_PROFILE_KIND.key).kind is SANDBOX_PROFILE_KIND
    assert app.ownership.registration(PUBLICATION_KIND.key).kind is PUBLICATION_KIND
    assert app.ownership.registration(VARIABLE_KIND.key).kind is VARIABLE_KIND
    for kind in (STATE_KIND, STATE_TEMPLATE_KIND, JQ_LIBRARY_FILE_KIND):
        assert app.ownership.registration(kind.key).kind is kind


async def test_a_start_empties_the_registry_its_modules_fill_again():
    app = TaiMCP(name="ownership-facet")
    app.ownership.register(_registration(WIDGETS))

    app._reset_declaration_registries()  # pyright: ignore[reportPrivateUsage]

    assert app._ownership_registry.registrations() == []  # pyright: ignore[reportPrivateUsage]
