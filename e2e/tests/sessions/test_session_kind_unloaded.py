"""A template whose kind the deployment no longer loads: its open is refused with the kind's name.

A template's create refuses a kind no plugin registers, so the template is written while the transient
kind is loaded, and the deployment is then restarted with the kind's setting off.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.httpapi import refusal_of
from tai42_e2e.session_driving import person, template
from tai42_e2e.stack import TaiStack
from tai42_e2e_kinds.names import TRANSIENT_KIND, TRANSIENT_KIND_LOADED

pytestmark = pytest.mark.needs("kind:versioning", "process:restart", "mutable")


async def test_an_open_of_a_template_whose_kind_was_dropped_since_is_refused_400(
    sessions_stack: TaiStack, uniq: Callable[[str], str]
) -> None:
    sessions_stack.restart_with_env({TRANSIENT_KIND_LOADED: "true"})
    api = person(sessions_stack, uniq)
    agent = await template(api, uniq, kind=TRANSIENT_KIND)

    sessions_stack.restart_with_env({TRANSIENT_KIND_LOADED: None})
    assert await refusal_of(api, "POST", "/api/sessions", json={"agent": agent}) == (
        400,
        f"kind {TRANSIENT_KIND} is not registered",
    )
    assert (await api.get(f"/api/sessions?agent={agent}"))["items"] == []
