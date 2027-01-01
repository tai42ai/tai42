"""A plugin's owned kinds are owned as the core's are: by the principal that acted, private to it.

The fixture plugin registers two kinds through ``tai42_app.ownership`` — the board, a team thing,
and the notebook, a personal thing — each served by a create, a list of the caller's reach and a
use asked of the one check, each called over MCP (the synchronous run-tool route is fenced to
administrators):

- over ``access_controlled_doors_stack`` (access control on) a create by an editor account's key
  is owned by the account, reached by the account's other key, and out of every other
  principal's list; another principal's use is refused ``<kind> <name> is not yours or does not
  exist``;
- over ``doors_stack`` (access control off) a create is owned by the ``deployment`` principal.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL

from tai42_e2e.stack import TaiStack
from tai42_e2e.team_things import out_of_reach

from ._ownership_support import (
    create_plugin_record,
    mcp_answer,
    mcp_refusal,
    plugin_records_listed,
    seed_principal,
    seed_second_key,
    slug,
)

pytestmark = pytest.mark.needs("setting:tool:e2e_board_create", "setting:tool:e2e_notebook_create")

# Each plugin kind by its one-form noun, the stem of its tools' names.
_PLUGIN_KINDS = pytest.mark.parametrize("noun", ["board", "notebook"])


async def _listed(stack: TaiStack, token: str | None, noun: str) -> set[str]:
    return set(await plugin_records_listed(stack, token, noun))


@pytest.mark.needs("kind:identity", "setting:seeded-access-control")
@_PLUGIN_KINDS
async def test_a_plugin_record_is_owned_by_the_principal_its_key_acts_as(
    access_controlled_doors_stack: TaiStack, uniq: Callable[[str], str], noun: str
) -> None:
    stack = access_controlled_doors_stack
    maker, other = seed_principal(stack, uniq), seed_principal(stack, uniq)
    name = slug(uniq, noun)

    created = await create_plugin_record(stack, maker.token, noun, name)
    assert created["owner"] == maker.owner_id, created
    assert (created["visibility"], created["shared_with"]) == ("private", None), created

    assert name in await _listed(stack, seed_second_key(stack, maker, uniq).token, noun)
    assert name not in await _listed(stack, other.token, noun)
    assert out_of_reach(noun, name) in await mcp_refusal(stack, other.token, f"e2e_{noun}_use", {"name": name})


@_PLUGIN_KINDS
async def test_a_plugin_record_is_the_deployments_with_access_control_off(
    doors_stack: TaiStack, uniq: Callable[[str], str], noun: str
) -> None:
    name = slug(uniq, noun)

    created = await create_plugin_record(doors_stack, None, noun, name)

    assert created["owner"] == DEPLOYMENT_PRINCIPAL, created
    assert name in await _listed(doors_stack, None, noun)
    used = await mcp_answer(doors_stack, None, f"e2e_{noun}_use", {"name": name})
    assert used == {"name": name, "used": True, "title": f"{noun} {name}"}, used
