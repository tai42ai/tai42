"""An installed skill, end to end. Opt-in: collects only with ``TAI_E2E_MARKETPLACE=1``.

The rho fixture provides one ``skill`` item whose folder holds a guide and a ``.py`` script. Its install writes the
folder as stored files a person's template names by ``item`` through ``tai agents create``, and a session opened
from the template holds the folder's two files, and no other, at the fake kind's ``skills_path``. The installed
skills' place refuses a door's delete. An update writes the new version's folder beside the old one: a session of
the template's first version still holds the first folder, and the template's next version is saved at the second;
an update back to the first version writes its folder again. The uninstall deletes both versions' folders, the
skills listing is empty, and the template's open and its save are refused. An install is refused where the
deployment keeps no stored files, and where the item's folder ships no file.
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tai42_e2e.catalog_seed import seed_rho_listing, seed_sigma_listing
from tai42_e2e.fixture_catalog import (
    RHO_PACKAGE,
    RHO_REF,
    RHO_SKILL,
    RHO_SKILL_FILES,
    RHO_V1_MARK,
    RHO_V1_VERSION,
    RHO_V2_VERSION,
    SIGMA_PACKAGE,
    SIGMA_REF,
    SIGMA_SKILL,
    SIGMA_VERSION,
    FixtureArtifacts,
)
from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.index_pages import listed_rows
from tai42_e2e.marketplace import MarketplaceService
from tai42_e2e.marketplace_installed import installed_refs
from tai42_e2e.pkgsource import FixturePackageIndex
from tai42_e2e.session_files import session_file
from tai42_e2e.session_setup import close, opened, person_key
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import run_tai
from tai42_e2e_kinds.names import FAKE_KIND
from tai42_e2e_waiting import wait_for_async

from ._market_support import FIXTURE_INDEX_LEG, plugin_absent, uninstall_complete

pytestmark = [
    FIXTURE_INDEX_LEG,
    pytest.mark.backendless,
    pytest.mark.needs(
        "kind:marketplace_store",
        "kind:storage",
        "kind:versioning",
        "mutable",
        "cli",
        "helper:registry",
        "helper:package-index",
        "setting:MARKETPLACE_URL",
        "setting:PIP_INDEX_URL",
        "setting:TAI_PLUGINS_DIR",
        "setting:agent-kind:e2e-fake-kind",
        "setting:fixture-plugin:rho",
        "setting:fixture-plugin:sigma",
    ),
]

#: The installed skills' place and its one-key refusal text.
_PLACE = ".tai42-skills"
_PLACE_REFUSAL = (
    "'{key}' is under the installed skills' place '.tai42-skills', which is written only through "
    "POST /api/marketplace/install, /update, /upgrade-all, /uninstall "
    "and the storage section of POST /api/backup/import"
)

#: The name a template gives the installed skill's folder.
_SKILL_NAME = "rho"


@pytest.fixture(scope="module")
def skill_fixtures_seeded(
    marketplace_service: MarketplaceService,
    package_index: FixturePackageIndex,
    fixture_artifacts: FixtureArtifacts,
) -> None:
    """Publish rho ``0.1.0`` + ``0.2.0`` and sigma ``0.1.0`` into this module's registry."""
    asyncio.run(seed_rho_listing(marketplace_service, package_index, fixture_artifacts))
    asyncio.run(seed_sigma_listing(marketplace_service, package_index, fixture_artifacts))


async def _skill_files(api: ApiClient, version: str | None = None) -> set[str]:
    """The ids of the stored files ``api``'s caller reaches under the rho item's folder, or one version's of it."""
    folder = f"{_PLACE}/{RHO_SKILL}/" if version is None else f"{_PLACE}/{RHO_SKILL}/{version}/"
    return {row["id"] for row in (await api.get("/api/storage/resources"))["resources"] if row["id"].startswith(folder)}


def _version_files(version: str) -> set[str]:
    """The ids a version's folder holds: the fixture's two files, no byte-code."""
    return {f"{_PLACE}/{RHO_SKILL}/{version}/{name}" for name in RHO_SKILL_FILES}


async def _session_skill(api: ApiClient, session_id: str, skills_path: str) -> tuple[list[str], bytes]:
    """The names the session's workspace holds in the skill's folder, sorted, and its script's bytes."""
    folder = f"{skills_path}/{_SKILL_NAME}"
    listing = await api.request_raw(
        "GET", f"/api/sessions/{session_id}/files/{folder}", headers={"Accept": "application/json"}
    )
    assert listing.status_code == 200, listing.text
    names = sorted(entry["name"] for entry in listing.json()["data"]["entries"])
    return names, await session_file(api, session_id, f"{folder}/probe.py")


def _skill_body() -> dict[str, Any]:
    """A template of the fake kind naming the installed rho skill by its item."""
    return {
        "kind": FAKE_KIND,
        "instructions": "Answer in one line.",
        "skills": [{"name": _SKILL_NAME, "item": RHO_SKILL}],
    }


async def _install(stack: TaiStack, ref: str, version: str) -> Any:
    return await stack.api().post("/api/marketplace/install", json={"ref": ref, "version": version}, timeout=240.0)


async def _update(stack: TaiStack, version: str) -> Any:
    return await stack.api().post("/api/marketplace/update", json={"ref": RHO_REF, "version": version}, timeout=240.0)


@pytest.mark.usefixtures("skill_fixtures_seeded")
async def test_an_installed_skill_reaches_a_session_through_a_template_and_leaves_with_its_uninstall(
    marketplace_skills_stack: TaiStack,
    uniq: Callable[[str], str],
    tmp_path: Path,
) -> None:
    stack = marketplace_skills_stack
    key = person_key(stack, uniq)
    api = key.api(stack.base_url())
    skills_path = (await listed_rows(api, "/api/agent-kinds"))[FAKE_KIND]["skills_path"]

    await _install(stack, RHO_REF, RHO_V1_VERSION)
    assert await _skill_files(api) == _version_files(RHO_V1_VERSION)
    [listed] = await api.get("/api/skills")
    assert (listed["name"], listed["version"]) == (RHO_SKILL, RHO_V1_VERSION)

    agent = uniq("skilled").replace("_", "-")
    document = {"name": agent, **_skill_body()}
    created = run_tai(stack.origin(), key.token, tmp_path, "agents", "create", "--body", json.dumps(document))
    assert created.returncode == 0, created.stderr
    [pinned] = json.loads(created.stdout)["skills"]
    assert (pinned["version"], pinned["source"]) == (RHO_V1_VERSION, f"{_PLACE}/{RHO_SKILL}/{RHO_V1_VERSION}")
    first = await opened(api, agent)
    names, probe = await _session_skill(api, first, skills_path)
    assert (names, RHO_V1_MARK.encode() in probe) == (sorted(RHO_SKILL_FILES), True)

    item_dir = f"{_PLACE}/{RHO_SKILL}"
    assert await refusal_of(stack.api(), "DELETE", f"/api/storage/dirs/{item_dir}") == (
        400,
        _PLACE_REFUSAL.format(key=item_dir),
    )
    assert await _skill_files(api) == _version_files(RHO_V1_VERSION)

    await _update(stack, RHO_V2_VERSION)
    assert await _skill_files(api) == _version_files(RHO_V1_VERSION) | _version_files(RHO_V2_VERSION)
    [listed] = await api.get("/api/skills")
    assert listed["version"] == RHO_V2_VERSION
    names, probe = await _session_skill(api, first, skills_path)
    assert (names, RHO_V1_MARK.encode() in probe) == (sorted(RHO_SKILL_FILES), True)
    saved = await api.post(f"/api/agents/{agent}/versions", json=_skill_body())
    [moved] = saved["skills"]
    assert (moved["version"], set(moved["files"])) == (RHO_V2_VERSION, _version_files(RHO_V2_VERSION))
    await close(api, first)

    await _update(stack, RHO_V1_VERSION)
    assert await _skill_files(api) == _version_files(RHO_V1_VERSION) | _version_files(RHO_V2_VERSION)
    [listed] = await api.get("/api/skills")
    assert listed["version"] == RHO_V1_VERSION

    await stack.api().post("/api/marketplace/uninstall", json={"ref": RHO_REF}, timeout=240.0)
    await wait_for_async(
        functools.partial(uninstall_complete, stack, RHO_REF, RHO_PACKAGE),
        deadline=30.0,
        message=f"{RHO_REF} never fully uninstalled",
    )
    assert await _skill_files(api) == set()
    assert await api.get("/api/skills") == []
    status, error = await refusal_of(api, "POST", "/api/sessions", json={"agent": agent})
    assert status == 404
    assert re.fullmatch(rf"file {re.escape(_PLACE)}/{RHO_SKILL}/\S+ is not yours or does not exist", error), error
    assert await refusal_of(api, "POST", f"/api/agents/{agent}/versions", json=_skill_body()) == (
        400,
        f"skill {_SKILL_NAME}: skill {RHO_SKILL} is not installed",
    )


@pytest.mark.usefixtures("skill_fixtures_seeded")
async def test_an_install_of_a_skill_whose_folder_ships_no_file_is_refused_and_unwound(
    marketplace_skills_stack: TaiStack,
) -> None:
    stack = marketplace_skills_stack
    body = {"ref": SIGMA_REF, "version": SIGMA_VERSION}
    assert await refusal_of(stack.api(), "POST", "/api/marketplace/install", json=body) == (
        409,
        f"plugin item {SIGMA_SKILL}: skill path skill holds no file in the installed package\n"
        "the previous plugin environment was restored",
    )
    assert SIGMA_REF not in await installed_refs(stack.api())
    assert plugin_absent(stack, SIGMA_PACKAGE)
    assert SIGMA_SKILL not in {row["name"] for row in await stack.api().get("/api/skills")}


@pytest.mark.usefixtures("skill_fixtures_seeded")
async def test_an_install_of_a_skill_on_a_deployment_without_stored_files_is_refused_before_pip(
    marketplace_no_store_stack: TaiStack,
) -> None:
    stack = marketplace_no_store_stack
    body = {"ref": RHO_REF, "version": RHO_V1_VERSION}
    refused = (501, "storage needs a storage-provider plugin")
    assert await refusal_of(stack.api(), "POST", "/api/marketplace/install/preview", json=body) == refused
    assert await refusal_of(stack.api(), "POST", "/api/marketplace/install", json=body) == refused
    assert plugin_absent(stack, RHO_PACKAGE)
