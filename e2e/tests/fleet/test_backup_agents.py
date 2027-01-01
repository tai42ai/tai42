"""A backup of a hook and a schedule that run an agent restores onto a second deployment in one import.

Each record's agent is checked against the templates the target holds, so the agents of the same backup restore
before the ``webhooks`` and the ``schedules`` sections.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable

import pytest

from tai42_e2e import Infra
from tai42_e2e.booting import boot_stack
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_setup import template

from ._fleet import build_backup_agents_stack

pytestmark = pytest.mark.needs(
    "kind:identity",
    "kind:backend",
    "kind:versioning",
    "store:redis",
    "setting:two-stacks",
    "setting:backend-scheduler-process",
    "setting:router:backup",
    "setting:seeded-access-control",
    "setting:agent-kind:e2e-fake-kind",
)

_SECTIONS = ["access_control", "versioned_documents", "webhooks", "schedules"]

#: A cadence no fire of which comes due while the test runs.
_CADENCE = {"kind": "interval", "every": 86400}


@pytest.mark.timeout(300)
async def test_one_import_restores_the_hook_and_the_schedule_of_an_agent_the_backup_carries(
    infra: Infra, tmp_path_factory: pytest.TempPathFactory, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    booted = functools.partial(
        contextlib.contextmanager(boot_stack),
        infra,
        builder=build_backup_agents_stack,
        resource_kwargs={"llm_base_url": llm_stub.base_url},
        seed_auth=True,
    )
    key, hook, schedule = (uniq(prefix).replace("_", "-") for prefix in ("bkp-key", "bkp-hook", "bkp-schedule"))
    with booted(tmp_path_factory.mktemp("source")) as source:
        api = source.api()
        agent = await template(api, uniq)
        target = {"target_kind": "agent", "target_name": agent, "runs_as": key}
        await api.post(
            "/api/auth/api-keys", json={"user_id": key, "description": "runs the agent", "scopes": ["e2e-all"]}
        )
        await api.post("/api/hooks", json={"name": hook, "topic": hook, **target})
        await api.post(
            "/api/schedules",
            json={"schedule_name": schedule, "cadence": _CADENCE, "input": {"text": "tick"}, **target},
        )
        export = await api.request_raw("POST", "/api/backup/export", json={"sections": _SECTIONS})
        assert export.status_code == 200, export.text
        document = export.json()
        assert document["errors"] == {}, document["errors"]

    with booted(tmp_path_factory.mktemp("target")) as restored:
        api = restored.api()
        result = await api.post("/api/backup/import", json={"document": document, "sections": _SECTIONS})

        assert result["ok"], result
        assert [result["sections"][name]["created"] for name in ("webhooks", "schedules")] == [1, 1], result
        (stored_hook,) = [row for row in (await api.get("/api/hooks"))["items"] if row["name"] == hook]
        (stored_schedule,) = [row for row in await api.get("/api/schedules") if row["name"] == schedule]
        for stored in (stored_hook, stored_schedule):
            assert {field: stored[field] for field in target} == target, stored
