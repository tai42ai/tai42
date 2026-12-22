"""A template's environment against the person's environment reach and the deployment's images, by both edges of the
template operations and at a session's doors: an image outside the images refused at ``POST /api/agents/validate``, a
reach of ``base`` refused by the projected ``validate_agent`` tool, a rollback to a version the reach no longer admits
refused, and such a version refused at a session's open, its fork and its move to it.

Each case acts as a principal of the neutral member ``e2e-lim-one`` and clears its override after.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient, refusal_of
from tai42_e2e.keys import mint_key_for
from tai42_e2e.manifests import LIMITS_NEUTRAL_MEMBERS, LIMITS_SANDBOX_IMAGES
from tai42_e2e.principals import ensure_human
from tai42_e2e.session_setup import close, opened, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import FAKE_KIND

pytestmark = pytest.mark.needs("kind:versioning", "setting:agent-kind:e2e-fake-kind")

_MEMBER = "e2e-lim-one"

_BASE_REACH_REFUSAL = "your environment reach is the base image only; packages or an image are not yours to set"

#: An image the deployment's images do not list.
_UNLISTED_IMAGE = "registry.example/acme/other:1"


def _draft(**fields: Any) -> dict[str, Any]:
    """A template body of the fake kind, with ``fields`` over it."""
    return {"kind": FAKE_KIND, "instructions": "Answer in one line.", **fields}


async def _member(stack: TaiStack, uniq: Callable[[str], str]) -> tuple[ApiClient, ApiClient, str]:
    """The root client, a client acting as the member's principal, and that client's raw key."""
    root = stack.api(port=stack.port_a)
    (principal,) = LIMITS_NEUTRAL_MEMBERS[_MEMBER]
    await ensure_human(root, principal)
    _, token = await mint_key_for(root, uniq, principal)
    return root, ApiClient(stack.origin(stack.port_a), auth_token=token), token


async def test_an_image_outside_the_deployment_s_images_is_refused_at_the_validate_route(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api, _ = await _member(limits_stack, uniq)
    await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})
    refused = await api.post("/api/agents/validate", json=_draft(environment={"image": _UNLISTED_IMAGE}), expect=400)
    assert refused == {
        "error": f"image {_UNLISTED_IMAGE} is not one of the deployment's allowed images "
        f"({', '.join(LIMITS_SANDBOX_IMAGES)})",
        "field": "environment",
    }
    listed = _draft(environment={"image": LIMITS_SANDBOX_IMAGES[0]})
    assert await api.post("/api/agents/validate", json=listed) == {"valid": True}


async def test_a_base_reach_refuses_packages_through_the_projected_validate_tool(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, _, token = await _member(limits_stack, uniq)
    await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": "base"})
    try:
        async with limits_stack.mcp(port=limits_stack.port_a, auth=token) as mcp:
            refused = await mcp.call_tool(
                "validate_agent",
                _draft(environment={"packages": {"apt": [], "pip": ["x"], "npm": []}}),
                raise_on_error=False,
            )
            plain = await mcp.call_tool("validate_agent", _draft(environment={}))
        text = "".join(getattr(part, "text", "") for part in refused.content)
        assert refused.is_error, text
        assert _BASE_REACH_REFUSAL in text, text
        assert not plain.is_error
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})


async def test_a_rollback_to_a_version_beyond_the_reach_now_is_refused_and_the_active_version_stays(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api, _ = await _member(limits_stack, uniq)
    await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})
    name = uniq("env").replace("_", "-")
    await api.post("/api/agents", json=_draft(name=name, environment={"image": LIMITS_SANDBOX_IMAGES[0]}))
    await api.post(f"/api/agents/{name}/versions", json=_draft())
    await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": "base"})
    try:
        assert await refusal_of(api, "POST", f"/api/agents/{name}/rollback", json={"version": 1}) == (
            400,
            _BASE_REACH_REFUSAL,
        )
        assert (await api.get(f"/api/agents/{name}"))["version"] == 2
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})


async def test_a_stored_environment_beyond_the_reach_now_is_refused_at_the_open_the_fork_and_the_move(
    limits_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    root, api, _ = await _member(limits_stack, uniq)
    await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})
    agent = await template(api, uniq)
    sessions: list[str] = []
    try:
        plain = await opened(api, agent)
        sessions.append(plain)
        packages = {"apt": [], "pip": ["x"], "npm": []}
        await api.post(f"/api/agents/{agent}/versions", json=_draft(environment={"packages": packages}))
        packaged = await opened(api, agent)
        sessions.append(packaged)
        await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": "base"})
        refused = (400, _BASE_REACH_REFUSAL)
        assert await refusal_of(api, "POST", "/api/sessions", json={"agent": agent}) == refused
        assert await refusal_of(api, "POST", f"/api/sessions/{packaged}/fork", json={}) == refused
        moved = await refusal_of(api, "POST", f"/api/sessions/{plain}/agent-version", json={"version": 2})
        assert moved == refused
        assert (await api.get(f"/api/sessions/{plain}"))["agent_version"] == 1
        await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})
        sessions.append(await opened(api, agent))
    finally:
        await root.put(f"/api/limits/{_MEMBER}", json={"environment_reach": None})
        for session_id in sessions:
            await close(api, session_id)
