"""jq library writes are serialized across the fleet.

Every write that changes the jq library (a state template's jq file, the library's own files)
runs under one fleet-wide lock, checks the library it makes against the stored library and
the stored programs, and only then writes. Two writes sent at once through two replicas that
each bring the same def therefore store one and refuse the other: the second is checked
against the library the first made.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.stack import TaiStack


def _template(name: str, prefix: str) -> dict:
    return {
        "kind": "state-template",
        "name": name,
        "schema": {"type": "object", "properties": {"items": {"type": "array"}}},
        "template_jq": {"answer": {"purpose": "input", "jq": {"content": f"{prefix}_answer"}}},
    }


@pytest.mark.needs("kind:states", "kind:storage", "topology:replicas", "mutable", "setting:router:backup")
async def test_two_replicas_installing_one_def_at_once_store_one_and_refuse_the_other(
    replicas_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    api_a = replicas_stack.api(port=replicas_stack.port_a)
    api_b = replicas_stack.api(port=replicas_stack.port_b)
    prefix = uniq("shared")
    first, second = uniq("lib-one").replace("_", "-"), uniq("lib-two").replace("_", "-")

    answers = await asyncio.gather(
        api_a.request_raw(
            "PUT",
            f"/api/state-templates/{first}",
            json={"document": _template(first, prefix), "jq": f"def {prefix}_answer: 1;\n"},
        ),
        api_b.request_raw(
            "PUT",
            f"/api/state-templates/{second}",
            json={"document": _template(second, prefix), "jq": f"def {prefix}_answer: 2;\n"},
        ),
    )

    assert sorted(answer.status_code for answer in answers) == [200, 422], [a.text for a in answers]
    stored, refused = (first, second) if answers[0].status_code == 200 else (second, first)
    refusal = next(answer for answer in answers if answer.status_code == 422)
    assert f"{prefix}_answer/0" in refusal.text, refusal.text

    # The stored template reads back with its jq file on both replicas; the refused one wrote nothing: no
    # document, and no jq file in the library the jq_library export carries whole.
    for api in (api_a, api_b):
        read = await api.get(f"/api/state-templates/{stored}")
        assert read["jq"].startswith(f"def {prefix}_answer:"), read
        missing = await api.request_raw("GET", f"/api/state-templates/{refused}")
        assert missing.status_code == 404, missing.text
        export = await api.request_raw("POST", "/api/backup/export", json={"sections": ["jq_library"]})
        assert export.status_code == 200, export.text
        files = export.json()["sections"]["jq_library"]["files"]
        assert f"state-templates/{stored}.jq" in files, files
        assert f"state-templates/{refused}.jq" not in files, files

    await api_a.delete(f"/api/state-templates/{stored}")
