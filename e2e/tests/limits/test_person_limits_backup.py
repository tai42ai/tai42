"""A person's limits in a backup: exported by the command line, imported onto a second deployment, in effect there."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS, build_limits_stack
from tai42_e2e.principals import ensure_members_principals
from tai42_e2e.stack import TaiStack
from tai42_e2e.tai_cli import cli_json, cli_text, run_tai

pytestmark = pytest.mark.needs(
    "kind:accounts",
    "cli",
    "setting:two-stacks",
    "setting:router:backup",
    "setting:seeded-access-control",
)

_PERSON = "e2e-lim-two"
_OVERRIDE = {"max_agents": 7, "network_reach": "tools-only"}


async def test_a_person_s_override_is_exported_and_in_effect_on_the_server_it_is_imported_on(
    limits_stack: TaiStack, infra: Infra, tmp_path_factory: pytest.TempPathFactory, tmp_path: Path
) -> None:
    root = limits_stack.api(port=limits_stack.port_a)
    await ensure_members_principals(root, LIMITS_NEUTRAL_MEMBERS)
    cleared = dict.fromkeys((await root.get(f"/api/limits/{_PERSON}"))["defaults"])
    await root.put(f"/api/limits/{_PERSON}", json={**cleared, **_OVERRIDE})
    assert limits_stack.auth_token is not None
    source = (limits_stack.origin(limits_stack.port_a), limits_stack.auth_token, tmp_path)

    listed = cli_json(run_tai(*source, "backup", "sections"))
    assert {"name": "person_limits", "secret": False} in listed
    exported = cli_text(run_tai(*source, "backup", "export", "--section", "person_limits", json_flag=False))
    document = json.loads(exported)
    assert document["sections"]["person_limits"][_PERSON] == _OVERRIDE

    booted = contextlib.contextmanager(boot_stack)
    with booted(infra, tmp_path_factory.mktemp("target"), build_limits_stack, seed_auth=True) as target:
        api = target.api(port=target.port_a)
        await ensure_members_principals(api, LIMITS_NEUTRAL_MEMBERS)
        result = await api.post("/api/backup/import", json={"document": document, "sections": ["person_limits"]})
        assert result["ok"], result
        read = await api.get(f"/api/limits/{_PERSON}")

    assert read["override"] == _OVERRIDE
    assert read["effective"] == {**read["defaults"], **_OVERRIDE}
