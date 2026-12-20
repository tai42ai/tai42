"""A template's save of an installed skill named by ``item``. Opt-in: collects only with ``TAI_E2E_MARKETPLACE=1``.

The rho fixture's skill item is installed once for the module. An editor's save resolves the entry's ``version`` and
``source`` from the manifest's entry and pins the folder's files, and the template reads back with them. A saver whose
role does not read stored files reads none of the folder's files, so its save is refused as an empty folder's is.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.catalog_seed import seed_rho_listing
from tai42_e2e.fixture_catalog import RHO_REF, RHO_SKILL, RHO_SKILL_FILES, RHO_V1_VERSION, FixtureArtifacts
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.pkgsource import FixturePackageIndex
from tai42_e2e.session_setup import account, person
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

from ._market_support import FIXTURE_INDEX_LEG

pytestmark = [
    FIXTURE_INDEX_LEG,
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:marketplace_store",
        "kind:storage",
        "kind:versioning",
        "kind:accounts",
        "mutable",
        "helper:registry",
        "helper:package-index",
        "setting:MARKETPLACE_URL",
        "setting:PIP_INDEX_URL",
        "setting:TAI_PLUGINS_DIR",
        "setting:agent-kind:e2e-fake-kind",
        "setting:fixture-plugin:rho",
    ),
]

#: The folder the save resolves for the rho skill item at its installed version.
_RHO_FOLDER = f".tai42-skills/{RHO_SKILL}/{RHO_V1_VERSION}"

#: The skills entry a template names the installed rho skill with.
_SKILL_ENTRY = {"name": "rho", "item": RHO_SKILL}


@pytest.fixture(scope="module")
def rho_installed(
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    fixture_artifacts: FixtureArtifacts,
    marketplace_skills_stack: TaiStack,
) -> TaiStack:
    """The skills stack with rho ``0.1.0`` published into this module's registry and installed."""
    asyncio.run(seed_rho_listing(marketplace_service, package_index, fixture_artifacts))
    install = {"ref": RHO_REF, "version": RHO_V1_VERSION}
    asyncio.run(marketplace_skills_stack.api().post("/api/marketplace/install", json=install, timeout=240.0))
    return marketplace_skills_stack


def _template(name: str) -> dict[str, object]:
    return {"name": name, "kind": FAKE_KIND, "instructions": "Answer in one line.", "skills": [_SKILL_ENTRY]}


async def test_a_save_resolves_an_installed_skill_s_version_source_and_files_and_reads_them_back(
    rho_installed: TaiStack, uniq: Callable[[str], str]
) -> None:
    api = person(rho_installed, uniq)
    name = uniq("tpl")
    created = await api.post("/api/agents", json=_template(name))
    [pinned] = created["skills"]
    assert {**pinned, "files": sorted(pinned["files"])} == {
        **_SKILL_ENTRY,
        "version": RHO_V1_VERSION,
        "source": _RHO_FOLDER,
        "files": sorted(f"{_RHO_FOLDER}/{file}" for file in RHO_SKILL_FILES),
    }
    assert (await api.get(f"/api/agents/{name}"))["skills"] == [pinned]


async def test_a_saver_whose_role_does_not_read_stored_files_is_refused_with_no_stored_file_under_the_folder(
    rho_installed: TaiStack, uniq: Callable[[str], str]
) -> None:
    role = uniq("no-storage").replace("_", "-")
    await rho_installed.api().post(
        "/api/auth/roles", json={"name": role, "base_tier": "editor", "grants": {"agents": "write"}}
    )
    _, api = await account(rho_installed, uniq, role=role)
    name = uniq("tpl")
    assert await api.post("/api/agents", json=_template(name), expect=400) == {
        "error": f"skill rho: no stored file under {_RHO_FOLDER}",
        "field": "skills",
    }
    assert name not in await listed_rows(api, "/api/agents")
