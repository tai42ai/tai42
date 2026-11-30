"""The platform's notice of a failed hook run, read through the notifications feed per principal.

Over ``owned_keys_stack`` (access control on, the Postgres accounts provider): a signed-in editor
registers a hook that runs as their key and whose condition jq cannot evaluate, a webhook fires
it, and the run is held as failed. Its notice is the platform's — no ``owner``, no ``key``,
``about`` the hook — read by the hook's owner through their account and by every administrator;
another member never reads it, and the maker's restricted key reads only the records its own acts
wrote, which the notice is not.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e import wait_for_async
from tai42_e2e.httpapi import ApiClient
from tai42_e2e.stack import TaiStack

from ._ownership_support import HOOKS, sign_in_person, slug

pytestmark = pytest.mark.needs(
    "probe-tools", "store:redis", "kind:identity", "kind:accounts", "setting:seeded-access-control"
)

# A condition jq cannot evaluate over the webhook body the case posts: the run fails on its
# first attempt as bad input and is held as failed.
_RAISING_CONDITION = ".any | tonumber > 0"


def _notices_of(listing: dict[str, Any], hook: str) -> list[dict[str, Any]]:
    return [note for note in listing["notifications"] if note["about"] == {"kind": "hooks", "name": hook}]


async def test_a_failed_hook_run_s_notice_is_about_its_hook_and_read_by_its_owner_and_every_administrator(
    owned_keys_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    stack = owned_keys_stack
    maker = await sign_in_person(stack, uniq, role="editor")
    other = await sign_in_person(stack, uniq, role="editor")
    admin = await sign_in_person(stack, uniq, role="admin")
    hook = slug(uniq, "failing-hook")
    await HOOKS.create(maker.key, hook, maker.key_id, {"condition": {"content": _RAISING_CONDITION}}, 200)

    fired = await ApiClient(stack.origin(stack.port_a)).request_raw(
        "POST", f"/universal_webhook/{hook}", json={"any": "payload"}
    )
    assert fired.status_code == 200, fired.text

    async def noticed() -> list[dict[str, Any]] | None:
        return _notices_of(await maker.account.get("/api/notifications"), hook) or None

    (notice,) = await wait_for_async(noticed, deadline=30.0, message=f"no notice names failed hook {hook!r}")
    assert (notice["owner"], notice["key"], notice["audience"]) == (None, None, None)
    assert hook in notice["message"]

    for administrator in (stack.api(port=stack.port_a), admin.account, admin.key):
        assert _notices_of(await administrator.get("/api/notifications"), hook) == [notice]
    for outsider in (other.account, other.key, maker.key):
        assert _notices_of(await outsider.get("/api/notifications"), hook) == []
