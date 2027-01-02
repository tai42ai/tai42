"""The installed agent kinds: a registration reads the declaration with its item; the listing reads them in process."""

from __future__ import annotations

import asyncio
import sys
import textwrap
from importlib import import_module
from pathlib import Path

import pytest
from tai42_contract.agent_kinds import ConnectionEntries, ConnectionsSetting

from tai42_skeleton.app import instance
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.marketplace.compat import CorePluginBootError
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import template_writes
from tai42_skeleton.operations.sessions.kinds import list_agent_kinds
from tai42_skeleton.sessions import kind_registry

from ._kinds import SIGNIN_CONNECTOR, NeutralKind, kind_item


def test_a_kind_registers_with_its_item_s_one_line() -> None:
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    installed = kind_registry.installed_kind("neutral")
    assert installed is not None
    assert installed.description == "The neutral kind."


def test_a_kind_no_item_registers_is_not_installed() -> None:
    assert kind_registry.installed_kind("neutral") is None


def test_a_signin_connector_its_item_ships_registers() -> None:
    kind = NeutralKind(
        "signing",
        connections_setting=ConnectionsSetting(name="NEUTRAL_CONNECTIONS", entries=ConnectionEntries),
        signin_connector="neutral_signin",
        signin_fallback_setting="NEUTRAL_FALLBACK",
    )
    item = kind_item("signing", connector=SIGNIN_CONNECTOR, signin_fallback_setting="NEUTRAL_FALLBACK")
    kind_registry.register_agent_kind(kind, item)
    assert kind_registry.installed_kind("signing") is not None


def test_a_signin_connector_its_item_does_not_ship_fails_the_registration() -> None:
    kind = NeutralKind("borrowing", signin_connector="neutral_signin")
    with pytest.raises(
        ValueError, match=r"^agent kind borrowing: signin_connector neutral_signin names no connector its item ships$"
    ):
        kind_registry.register_agent_kind(kind, kind_item("borrowing"))
    assert kind_registry.installed_kind("borrowing") is None


def test_a_setting_in_two_roles_fails_the_registration() -> None:
    kind = NeutralKind(
        "doubled",
        connections_setting=ConnectionsSetting(name="NEUTRAL_SHARED", entries=ConnectionEntries),
        signin_connector="neutral_signin",
        signin_fallback_setting="NEUTRAL_SHARED",
    )
    with pytest.raises(
        ValueError,
        match=r"^agent kind doubled: NEUTRAL_SHARED is both its connections setting and its sign-in fall-back$",
    ):
        kind_registry.register_agent_kind(
            kind, kind_item("doubled", connector=SIGNIN_CONNECTOR, signin_fallback_setting="NEUTRAL_SHARED")
        )
    assert kind_registry.installed_kind("doubled") is None


def test_a_fallback_setting_with_no_signin_connector_its_item_declaring_none_fails_naming_both() -> None:
    kind = NeutralKind("unsigned", signin_fallback_setting="NEUTRAL_FALLBACK")
    with pytest.raises(
        ValueError,
        match=(
            r"^agent kind unsigned: signin_fallback_setting NEUTRAL_FALLBACK names no signin_connector; "
            r"agent kind unsigned: signin_fallback_setting NEUTRAL_FALLBACK is not declared by its item$"
        ),
    ):
        kind_registry.register_agent_kind(kind, kind_item("unsigned"))
    assert kind_registry.installed_kind("unsigned") is None


def test_a_fallback_setting_its_item_does_not_declare_fails_the_registration() -> None:
    kind = NeutralKind("signing", signin_connector="neutral_signin", signin_fallback_setting="NEUTRAL_FALLBACK")
    with pytest.raises(
        ValueError, match=r"^agent kind signing: signin_fallback_setting NEUTRAL_FALLBACK is not declared by its item$"
    ):
        kind_registry.register_agent_kind(kind, kind_item("signing", connector=SIGNIN_CONNECTOR))
    assert kind_registry.installed_kind("signing") is None


def test_a_fallback_setting_its_item_declares_and_the_kind_does_not_name_fails_the_registration() -> None:
    kind = NeutralKind("signing", signin_connector="neutral_signin")
    item = kind_item("signing", connector=SIGNIN_CONNECTOR, signin_fallback_setting="NEUTRAL_FALLBACK")
    with pytest.raises(
        ValueError,
        match=(
            r"^agent kind signing: its item declares signin_fallback_setting NEUTRAL_FALLBACK, "
            r"which the kind's signin_fallback_setting does not name$"
        ),
    ):
        kind_registry.register_agent_kind(kind, item)
    assert kind_registry.installed_kind("signing") is None


def test_a_skills_path_outside_the_workspace_fails_the_registration() -> None:
    with pytest.raises(
        ValueError, match=r"^agent kind neutral: skills_path /etc is not a directory inside /workspace$"
    ):
        kind_registry.register_agent_kind(NeutralKind(skills_path="/etc"), kind_item())


def test_a_second_registration_of_one_name_is_refused() -> None:
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    with pytest.raises(ValueError, match=r"^agent kind neutral is already registered$"):
        kind_registry.register_agent_kind(NeutralKind(), kind_item())


def test_a_staged_registration_serves_only_once_committed() -> None:
    kind_registry.begin_staging()
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    assert kind_registry.installed_kind("neutral") is None
    kind_registry.commit_staging()
    assert kind_registry.installed_kind("neutral") is not None


def test_an_aborted_build_leaves_the_served_kinds_untouched() -> None:
    kind_registry.register_agent_kind(NeutralKind(), kind_item())
    kind_registry.begin_staging()
    kind_registry.register_agent_kind(NeutralKind("other"), kind_item("other"))
    kind_registry.abort_staging()
    assert [installed.kind.name for installed in kind_registry.installed_kinds()] == ["neutral"]


def _packaged_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str, *item_names: str) -> None:
    root = tmp_path / package
    root.mkdir()
    (root / "__init__.py").write_text("")
    items = "".join(
        f"  - kind: agent-kind\n"
        f"    name: {item_name}\n"
        f"    module: {package}.kind\n"
        f'    description: "Runs the packaged engine."\n'
        for item_name in item_names
    )
    (root / "tai-plugin.yml").write_text(
        textwrap.dedent(
            f"""\
            spec_version: 1
            namespace: neutral
            name: {package.replace("_", "-")}
            package: {package.replace("_", "-")}
            version: 0.0.0
            description: "A packaged kind."
            license: Apache-2.0
            contract: ">=0.1,<1000"
            categories: [dev]
            provides:
            """
        )
        + items
    )
    (root / "kind.py").write_text(
        "from tests.operations.sessions._kinds import NeutralKind\n\nclass PackagedKind(NeutralKind):\n    pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, package, raising=False)


def test_a_kind_s_item_is_the_one_packaged_beside_its_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _packaged_plugin(tmp_path, monkeypatch, "neutral_kind_pkg", "packaged")
    packaged_kind = import_module("neutral_kind_pkg.kind").PackagedKind

    item = kind_registry.kind_item(packaged_kind("packaged"))
    assert (item.name, item.description) == ("packaged", "Runs the packaged engine.")


def test_a_kind_its_package_names_no_item_of_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _packaged_plugin(tmp_path, monkeypatch, "neutral_kind_other", "packaged")
    packaged_kind = import_module("neutral_kind_other.kind").PackagedKind

    with pytest.raises(
        ValueError,
        match=r"^agent kind stray: the plugin packaged as neutral_kind_other provides no agent-kind item stray$",
    ):
        kind_registry.kind_item(packaged_kind("stray"))


async def test_the_listing_reports_each_kind_s_declaration() -> None:
    kind_registry.register_agent_kind(
        NeutralKind("signing", signin_connector="neutral_signin"), kind_item("signing", connector=SIGNIN_CONNECTOR)
    )
    kind_registry.register_agent_kind(NeutralKind(skills_path="engine/skills"), kind_item())
    listing = await list_agent_kinds()
    assert listing["total"] == 2
    neutral, signing = listing["items"]
    assert neutral["name"] == "neutral"
    assert neutral["description"] == "The neutral kind."
    assert neutral["skills_path"] == "engine/skills"
    assert neutral["signin_connector"] is None
    assert neutral["capabilities"].images is True
    assert neutral["kind_settings_schema"]["properties"]["depth"]["type"] == "integer"
    assert signing["signin_connector"] == "neutral_signin"


def test_the_facet_registers_a_kind_with_its_packaged_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _packaged_plugin(tmp_path, monkeypatch, "neutral_kind_facet", "packaged")
    packaged_kind = import_module("neutral_kind_facet.kind").PackagedKind

    kind = packaged_kind("packaged")
    instance.app.agent_kinds.register(kind)
    assert instance.app.agent_kinds.get("packaged") is kind
    assert instance.app.agent_kinds.get("absent") is None


def test_a_refused_kind_aborts_the_boot_naming_its_module_and_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _packaged_plugin(tmp_path, monkeypatch, "neutral_kind_refused", "refused")
    (tmp_path / "neutral_kind_refused" / "kind.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        "from tests.operations.sessions._kinds import NeutralKind\n\n"
        "class RefusedKind(NeutralKind):\n    pass\n\n"
        "tai42_app.agent_kinds.register(RefusedKind('refused', signin_connector='neutral_signin'))\n"
    )
    manifest = Manifest.model_validate({"agents": [{"title": "refused", "module": "neutral_kind_refused.kind"}]})

    async def boot() -> None:
        async with instance.app.app_context(manifest):
            pass

    with pytest.raises(CorePluginBootError) as refused:
        asyncio.run(boot())
    message = str(refused.value)
    assert "'neutral_kind_refused.kind'" in message
    assert "agent kind refused: signin_connector neutral_signin names no connector its item ships" in message
    assert kind_registry.installed_kind("refused") is None


def _two_kinds_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, package: str) -> str:
    """A packaged module registering the kinds ``kept`` and ``dropped`` at its import; its module path.

    The kinds' class lives in the sibling module ``engine``, which no ``agents:`` entry names.
    """
    _packaged_plugin(tmp_path, monkeypatch, package, "kept", "dropped")
    (tmp_path / package / "engine.py").write_text(
        "from tests.operations.sessions._kinds import NeutralKind\n\nclass PackagedKind(NeutralKind):\n    pass\n"
    )
    (tmp_path / package / "kind.py").write_text(
        "from tai42_contract.app import tai42_app\n"
        f"from {package}.engine import PackagedKind\n\n"
        "tai42_app.agent_kinds.register(PackagedKind('kept'))\n"
        "tai42_app.agent_kinds.register(PackagedKind('dropped'))\n"
    )
    monkeypatch.delitem(sys.modules, f"{package}.engine", raising=False)
    monkeypatch.delitem(sys.modules, f"{package}.kind", raising=False)
    return f"{package}.kind"


def _agents_manifest(module: str, **selection: list[str]) -> Manifest:
    return Manifest.model_validate({"agents": [{"title": "kinds", "module": module, **selection}]})


async def _listed_kinds() -> list[str]:
    return [item["name"] for item in (await list_agent_kinds())["items"]]


async def _refusal_of_a_template_of(kind: str) -> str:
    with pytest.raises(BadRequestError) as refused:
        await template_writes.validate_agent(kind=kind, instructions="be brief")
    return str(refused.value)


@pytest.mark.parametrize(
    "selection",
    [{"include": ["kept"]}, {"exclude": ["dropped"]}],
    ids=["include", "exclude"],
)
def test_a_kind_its_agents_entry_does_not_admit_is_not_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: dict[str, list[str]]
) -> None:
    module = _two_kinds_plugin(tmp_path, monkeypatch, f"neutral_kind_{next(iter(selection))}")

    async def boot() -> None:
        async with instance.app.app_context(_agents_manifest(module, **selection)):
            assert await _listed_kinds() == ["kept"]
            assert await _refusal_of_a_template_of("dropped") == "kind dropped is not registered"

    asyncio.run(boot())


def test_an_entry_with_no_selection_registers_every_kind_of_its_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _two_kinds_plugin(tmp_path, monkeypatch, "neutral_kind_open")

    async def boot() -> None:
        async with instance.app.app_context(_agents_manifest(module)):
            assert await _listed_kinds() == ["dropped", "kept"]

    asyncio.run(boot())


def test_a_reload_with_a_changed_include_registers_the_kinds_it_now_admits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _two_kinds_plugin(tmp_path, monkeypatch, "neutral_kind_reload")

    async def boot() -> None:
        async with instance.app.app_context(_agents_manifest(module, include=["kept"])):
            await instance.app.lifecycle.reload_registries(_agents_manifest(module, include=["dropped"]))
            assert await _listed_kinds() == ["dropped"]
            assert await _refusal_of_a_template_of("kept") == "kind kept is not registered"

    asyncio.run(boot())
