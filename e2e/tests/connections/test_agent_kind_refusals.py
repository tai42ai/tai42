"""The registration refusals a kind's declaration may meet, each aborting the boot that loads it.

A real wheel, built from the ``fixtures/refused_kinds`` source tree, is laid into the current
plugin layer build of every stack here. A kind naming its connections setting among its credential
settings, one naming as its sign-in a connector its item does not ship, one naming a sign-in
fall-back setting and no sign-in connector, its item declaring none, one naming a sign-in
fall-back setting its item does not declare, and one whose item ships a connector it does not name
as its sign-in fail their registration: the import of the item's module, so the boot aborts naming
the module and every reason.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from tai42_e2e import StackConfig, StackResources
from tai42_e2e.manifests import agent_kind_row, build_minimal_stack, with_laid_plugin
from tai42_e2e.plugin_layer import LaidPlugin, lay_fixture_plugin
from tai42_e2e.stack import TaiStack
from tai42_e2e.variants import Variants
from tai42_e2e_kinds.names import SIGNIN_CONNECTOR

_FIXTURE_SOURCE = Path(__file__).resolve().parents[2] / "fixtures" / "refused_kinds"
_DOUBLED_KIND = "e2e-doubled-kind"
_DOUBLED_SETTING = "E2E_DOUBLED_KEY"
_DOUBLED_KIND_MODULE = "tai_e2e_refusedkinds.doubled_kind"
_UNSIGNED_KIND = "e2e-unsigned-kind"
_UNSIGNED_KIND_MODULE = "tai_e2e_refusedkinds.unsigned_kind"
_UNSHIPPED_KIND = "e2e-unshipped-kind"
_UNSHIPPED_KIND_MODULE = "tai_e2e_refusedkinds.unshipped_kind"
_UNNAMED_KIND = "e2e-unnamed-kind"
_UNNAMED_KIND_MODULE = "tai_e2e_refusedkinds.unnamed_kind"
_UNDECLARED_KIND = "e2e-undeclared-kind"
_UNDECLARED_KIND_MODULE = "tai_e2e_refusedkinds.undeclared_kind"


@pytest.fixture(scope="module")
def laid_plugin(tmp_path_factory: pytest.TempPathFactory) -> LaidPlugin:
    """A plugins directory whose current layer build holds the refused kinds' plugin, from its built wheel.

    Its dependencies, ``tai42-contract`` and ``tai42-e2e``, are the image's own."""
    return lay_fixture_plugin(_FIXTURE_SOURCE, "1.0.0", tmp_path_factory.mktemp("refused-kinds"))


def _refused_kind_stack(laid_plugin: LaidPlugin, module: str) -> Callable[[StackResources, Variants], StackConfig]:
    """A minimal-stack builder over ``laid_plugin`` whose manifest loads the refused kind item ``module``."""

    def builder(res: StackResources, variants: Variants) -> StackConfig:
        base = build_minimal_stack(res, variants)
        manifest = {**base.manifest, "agents": [*base.manifest.get("agents", []), agent_kind_row(module)]}
        return with_laid_plugin(replace(base, name="refused-kind", manifest=manifest), res, laid_plugin)

    return builder


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR", "setting:agent-kind:e2e-doubled-kind")
async def test_a_kind_naming_its_connections_setting_among_its_credential_settings_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    refusal = f"agent kind {_DOUBLED_KIND}: {_DOUBLED_SETTING} is both a credential setting and its connections setting"
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(_refused_kind_stack(laid_plugin, _DOUBLED_KIND_MODULE))
    assert _DOUBLED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR", "setting:agent-kind:e2e-unshipped-kind")
async def test_a_kind_naming_a_connector_its_item_does_not_ship_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    refusal = f"agent kind {_UNSHIPPED_KIND}: signin_connector {SIGNIN_CONNECTOR} names no connector its item ships"
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(_refused_kind_stack(laid_plugin, _UNSHIPPED_KIND_MODULE))
    assert _UNSHIPPED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR", "setting:agent-kind:e2e-unsigned-kind")
async def test_a_kind_naming_a_fallback_setting_and_no_signin_connector_aborts_the_boot_naming_both_refusals(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    refusals = (
        f"agent kind {_UNSIGNED_KIND}: signin_fallback_setting E2E_UNSIGNED_FALLBACK names no signin_connector; "
        f"agent kind {_UNSIGNED_KIND}: signin_fallback_setting E2E_UNSIGNED_FALLBACK is not declared by its item"
    )
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(_refused_kind_stack(laid_plugin, _UNSIGNED_KIND_MODULE))
    assert _UNSIGNED_KIND_MODULE in str(aborted.value)
    assert refusals in str(aborted.value)


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR", "setting:agent-kind:e2e-undeclared-kind")
async def test_a_kind_naming_a_fallback_setting_its_item_does_not_declare_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    refusal = (
        f"agent kind {_UNDECLARED_KIND}: signin_fallback_setting E2E_UNDECLARED_FALLBACK is not declared by its item"
    )
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(_refused_kind_stack(laid_plugin, _UNDECLARED_KIND_MODULE))
    assert _UNDECLARED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)


@pytest.mark.needs("no-stack", "process", "files", "setting:TAI_PLUGINS_DIR", "setting:agent-kind:e2e-unnamed-kind")
async def test_a_kind_whose_item_ships_a_connector_it_does_not_name_as_its_sign_in_aborts_the_boot(
    fresh_stack: Callable[..., TaiStack], laid_plugin: LaidPlugin
) -> None:
    refusal = (
        f"agent kind {_UNNAMED_KIND}: its item ships connector e2e_unnamed_signin, which signin_connector does not name"
    )
    with pytest.raises(RuntimeError) as aborted:
        fresh_stack(_refused_kind_stack(laid_plugin, _UNNAMED_KIND_MODULE))
    assert _UNNAMED_KIND_MODULE in str(aborted.value)
    assert refusal in str(aborted.value)
