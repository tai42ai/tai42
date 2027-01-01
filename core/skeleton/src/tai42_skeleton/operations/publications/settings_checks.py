"""The settings a create and a save of a publication are sent, and the refusals both make of them."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from tai42_contract.publications import PUBLICATION_KIND, PublicationSettings

from tai42_skeleton.authz.execution import live_fingerprint
from tai42_skeleton.interactions.asker_context import current_session_asker
from tai42_skeleton.operations._authority import assert_runs_as_bindable, resolve_caller
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.publications.bodies import APP_KIND
from tai42_skeleton.publications.kinds import PLATFORM_KINDS, installed_page_kinds, page_kind
from tai42_skeleton.publications.names import check_custom_domain
from tai42_skeleton.sandbox_profiles.pointer import refuse_sandbox_profile
from tai42_skeleton.sessions.calling_session_reach import tools_refusal
from tai42_skeleton.sessions.tool_reach import bound_tool_reach


class SettingsWithRunsAs(PublicationSettings):
    """A publication's settings and what the tools of its page run as: a key of the owner's, or the owner's account."""

    runs_as: str | None = None


def kind_names() -> list[str]:
    """Every kind a publication may have here: the platform's own, then the page kinds."""
    return [*PLATFORM_KINDS, *(kind.name for kind in installed_page_kinds())]


def refuse_unknown_kind(kind: str) -> None:
    """Refuse a ``kind`` the deployment does not have, naming those it has."""
    if kind not in kind_names():
        raise _no_such_kind(kind)


def _no_such_kind(kind: str) -> BadRequestError:
    return BadRequestError(f"no such kind: {kind}; the kinds are {', '.join(kind_names())}", extra={"field": "kind"})


async def _accepted_target(kind: str, target: str | None, owner: str) -> str | None:
    """The target to store, a page kind's in the form its own check answers; no other kind takes one."""
    if kind in PLATFORM_KINDS:
        if target is not None:
            raise BadRequestError(f"a {kind} publication takes no target", extra={"field": "target"})
        return None
    page = page_kind(kind)
    if page is None:
        raise _no_such_kind(kind)
    try:
        return await page.check_target(target, owner=owner)
    except ValueError as exc:
        raise BadRequestError(str(exc), extra={"field": "target"}) from exc


async def _refuse_profile(kind: str, profile: str, owner: str) -> None:
    if kind != APP_KIND:
        raise BadRequestError(f"a {kind} publication takes no sandbox profile", extra={"field": "sandbox_profile"})
    await refuse_sandbox_profile(profile, owner)


async def _refuse_beyond_calling_session(added: Sequence[str]) -> None:
    """Refuse a tool among ``added`` the calling session cannot call; outside a session nothing is asked."""
    if current_session_asker() is None:
        return
    refusal = await tools_refusal([*added])
    if refusal is None:
        # That compare passes over a name no tool has, and one the session's identity may not use.
        reached = await bound_tool_reach([*added])
        beyond = (name for name in added if name not in reached)
        refusal = next((f"tool {name} is not in the calling session's reach" for name in beyond), None)
    if refusal is not None:
        raise BadRequestError(refusal, extra={"field": "tools"})


async def accepted_settings(
    kind: str, sent: PublicationSettings, *, owner: str, held_tools: Collection[str]
) -> dict[str, Any]:
    """The settings ``sent`` names, as a publication of ``kind`` stores them; the first it does not take is refused.

    ``owner`` is the publication's owner, whose use of a profile and of a target is asked. ``held_tools`` are
    the tools the publication lists already, which a write from inside a session keeps whoever listed them.
    """
    accepted = sent.model_dump(include=set(PublicationSettings.model_fields), exclude_unset=True)
    if "target" in accepted:
        accepted["target"] = await _accepted_target(kind, sent.target, owner)
    if sent.sandbox_profile is not None:
        await _refuse_profile(kind, sent.sandbox_profile, owner)
    if sent.domain is not None:
        accepted["domain"] = check_custom_domain(sent.domain)
    if "tools" in accepted:
        await _refuse_beyond_calling_session([name for name in sent.tools if name not in held_tools])
    return accepted


async def runs_as_fields(runs_as: str | None, owner: str) -> dict[str, str | None]:
    """The ownership fields of a publication whose tools run as ``runs_as``, a key of ``owner``'s.

    ``None`` is ``owner``'s own account, bound to its anchor. A key ``owner`` does not hold and an account named
    as the key are refused.
    """
    if runs_as is None:
        return {"runs_as": owner, "runs_as_fingerprint": await live_fingerprint(owner)}
    noun = PUBLICATION_KIND.noun.one
    fingerprint = await assert_runs_as_bindable(await resolve_caller(), noun, runs_as, owner=owner)
    return {"runs_as": runs_as, "runs_as_fingerprint": fingerprint}


__all__ = ["SettingsWithRunsAs", "accepted_settings", "kind_names", "refuse_unknown_kind", "runs_as_fields"]
