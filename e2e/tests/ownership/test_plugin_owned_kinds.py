"""A plugin's owned kinds are owned as the core's are: by the principal that acted, private to it.

The fixture plugin registers two kinds through ``tai42_app.ownership`` — the board, a team thing,
and the notebook, a personal thing — each served by a create, a list of the caller's reach and a
use asked of the one check, run through the run-tool door:

- over ``access_controlled_doors_stack`` (access control on) a create by an editor account's key
  is owned by the account, reached by the account's other key, and out of every other
  principal's list; another principal's use is refused ``404 <kind> <name> is not yours or does
  not exist``;
- over ``doors_stack`` (access control off) a create is owned by the ``deployment`` principal.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._ownership_support import as_key, out_of_reach, run_tool, seed_principal, seed_second_key, slug

pytestmark = pytest.mark.needs("setting:tool:e2e_board_create", "setting:tool:e2e_notebook_create")

# Each plugin kind by its one-form noun, the stem of its tools' names.
_PLUGIN_KINDS = pytest.mark.parametrize("noun", ["board", "notebook"])


async def _create(api: ApiClient, noun: str, name: str) -> dict[str, Any]:
    answer = await run_tool(api, f"e2e_{noun}_create", {"name": name, "title": f"{noun} {name}"})
    assert answer["kind"] == "result", answer
    return answer["result"]


async def _listed(api: ApiClient, noun: str) -> set[str]:
    answer = await run_tool(api, f"e2e_{noun}_list", {})
    assert answer["kind"] == "result", answer
    return {row["name"] for row in answer["result"]}


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
@_PLUGIN_KINDS
async def test_a_plugin_record_is_owned_by_the_principal_its_key_acts_as(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], noun: str
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, noun)

    created = await _create(as_key(stack, maker), noun, name)
    assert created["owner"] == maker.owner_id, created
    assert (created["visibility"], created["shared_with"]) == ("private", None), created

    assert name in await _listed(as_key(stack, seed_second_key(stack, maker, uniq)), noun)
    assert name not in await _listed(as_key(stack, other), noun)
    refusal = await run_tool(as_key(stack, other), f"e2e_{noun}_use", {"name": name}, expect=404)
    assert refusal["error"] == out_of_reach(noun, name), refusal


@_PLUGIN_KINDS
async def test_a_plugin_record_is_the_deployments_with_access_control_off(
    doors_stack: TaiStack, uniq: Callable[[str], str], noun: str
) -> None:
    api = doors_stack.api()
    name = slug(uniq, noun)

    created = await _create(api, noun, name)

    assert created["owner"] == DEPLOYMENT_PRINCIPAL, created
    assert name in await _listed(api, noun)
    used = await run_tool(api, f"e2e_{noun}_use", {"name": name})
    assert used["result"] == {"name": name, "used": True, "title": f"{noun} {name}"}, used
