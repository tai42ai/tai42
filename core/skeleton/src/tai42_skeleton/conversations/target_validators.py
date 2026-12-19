"""The process-wide conversation target-bind-validator registry and the route bind check.

The body behind ``app.conversations.register_target_validator``: a plugin registers a bind
validator for the one target it OWNS, keyed ``(kind, name)``. The route bind check
(:func:`target_bind_refusal_lines`) resolves a route's target to its registered owner (an agent
template or a session is its own name; a tool walks its ``parent_tool`` chain, so a preset inherits
its base tool's owner), runs the platform's OWN rules plus that one owner validator, and returns the refusal
lines a route write joins into the 422. The validators are passed the route's full create model
and the target's candidate body, so an owner can judge a not-yet-active version of the target.

The registry is reset on every ``start()`` (like the preset write-validator registry) so a
reload re-imports the plugin modules and re-registers cleanly; a duplicate ``(kind, name)``
within one load raises loudly — a name has one owner, and a silent overwrite could swap a
target's bind gate out from under it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.tools.tool_transform import TransformedTool
from tai42_contract.conversations import (
    ConversationRoute,
    ConversationRouteCreate,
    ConversationTargetKind,
    TargetBindValidator,
)
from tai42_contract.interactions import CALLER_ASK_TOOL, CallerAskLanding, binds_caller_ask
from tai42_contract.presets import PresetBody
from tai42_contract.presets.errors import PresetNotFoundError
from tai42_kit.db import component_store_configured

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.presets.baked import baked_closest_to_base

if TYPE_CHECKING:
    from tai42_contract.agent import Agent


class TargetBindValidatorRegistry:
    """The registered target-bind validators, keyed by ``(target_kind, target_name)``."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self._validators: dict[tuple[str, str], TargetBindValidator] = {}

    def register(self, target_kind: ConversationTargetKind, target_name: str, validator: TargetBindValidator) -> None:
        """Register ``validator`` for the ``(target_kind, target_name)`` a plugin owns; a duplicate raises loudly."""
        key = (target_kind, target_name)
        if key in self._validators:
            raise ValueError(f"conversation target validator for {target_kind!r} {target_name!r} is already registered")
        self._validators[key] = validator

    def get(self, target_kind: str, target_name: str) -> TargetBindValidator | None:
        """The validator registered for ``(target_kind, target_name)``, or ``None`` when none is."""
        return self._validators.get((target_kind, target_name))

    def reset(self) -> None:
        """Clear every registered validator (called on each ``start()``)."""
        self._validators.clear()


def _reply_resume_missing(reply_expr: object, resume_expr: object) -> list[str]:
    """Which of ``reply_expr`` / ``resume_expr`` a route is missing — the caller-ask landing rule.

    A caller ask lands on a route IFF it carries BOTH: ``reply_expr`` (to map the answer back to the
    caller) and ``resume_expr`` (to resume the parked run). This is the ONE source the route-create
    check and the run-time landing both read, so the two cannot drift.
    """
    return [field for field, value in (("reply_expr", reply_expr), ("resume_expr", resume_expr)) if value is None]


def _ask_reply_resume_gaps(tool_names: object, *, reply_expr: object, resume_expr: object) -> list[str]:
    """The route fields a tool set that binds the caller-ask tool is missing, or ``[]`` when it needs none.

    A tool set that does not name the caller-ask tool needs neither field; one that does needs the
    full landing (:func:`_reply_resume_missing`).
    """
    if not binds_caller_ask(tool_names):
        return []
    return _reply_resume_missing(reply_expr, resume_expr)


def caller_ask_landing_for_route(route: ConversationRoute) -> CallerAskLanding:
    """The caller-ask landing a conversation route declares: it CAN land iff it has both exprs.

    The door passes this to :func:`~tai42_contract.interactions.declare_caller_ask_landing` around the
    run, and the ask park seam reads it. Same rule as the route-create check, so a caller ask refused
    at create and one failed at the seam agree.
    """
    return CallerAskLanding(
        can_land=not _reply_resume_missing(route.reply_expr, route.resume_expr), label=route.route_name
    )


async def caller_ask_landing_for_tool_route(route: ConversationRoute) -> CallerAskLanding | None:
    """The caller-ask landing a ``target_kind=tool`` route declares around its run, or ``None``.

    A run whose caller-ask the route's reply/resume landing governs — an agent's (its run tool, or a preset over it)
    and a model call's (a target whose declared run kind, read through its base chain, is ``model-call``) — gets the
    route's landing, the same rule the bind check (:func:`_platform_target_lines`) applies at the route's write. Any
    other tool binds its own resume continuation and delivers the answer through the door's park-completion
    binding, so the door makes no claim (``None``) and a missing ``resume_expr`` does not refuse its park.
    """
    from tai42_skeleton.app import instance

    base = await _resolve_base_tool_name(route.target_name)
    if base in instance.app.agents.all_agents() or await _runs_model_call(route.target_name):
        return caller_ask_landing_for_route(route)
    return None


async def _runs_model_call(target_name: str) -> bool:
    """Whether a dispatch of ``target_name`` starts a model call, its run kind read through its base chain."""
    from tai42_skeleton.app import instance
    from tai42_skeleton.operations.model_call.names import MODEL_CALL_RUN_KIND

    return await instance.app.tools.run_kind(target_name) == MODEL_CALL_RUN_KIND


def _agent_declared_tool_names(agent: Agent) -> object:
    """An agent's statically-declared ``tool_names`` — the fixed tool set it always binds.

    Read from the contract's :attr:`~tai42_contract.agent.Agent.tool_names` declaration; an agent
    that resolves its tools at run time declares ``None``.
    """
    return agent.tool_names


async def _resolve_base_tool_name(target_name: str) -> str:
    """Walk a tool target's ``parent_tool`` chain to its root base tool name.

    A preset is a transform of its base tool, so a preset resolves to the base tool (or agent run
    tool) it is built on. A name the live registry does not know resolves to itself — its existence
    is asserted before the bind check runs, so a miss here is nothing to walk.
    """
    from tai42_skeleton.app import instance
    from tai42_skeleton.tools.binding import UnknownToolError

    try:
        tool_obj = await instance.app.tools.get_tool(target_name)
    except UnknownToolError:
        return target_name
    while isinstance(tool_obj, TransformedTool):
        tool_obj = tool_obj.parent_tool
    return tool_obj.name


async def _resolve_target_owner(create: ConversationRouteCreate) -> tuple[str, str]:
    """The ``(kind, name)`` a route's target RESOLVES to.

    An ``agent`` template or a ``session`` target is its own name. A ``tool`` target walks its
    ``parent_tool`` chain to its base tool; when that base is a registered agent's run tool the target
    resolves to that agent (every agent is also a tool, and a preset can sit over an agent base),
    otherwise to the base tool itself. This is the owner the registered validator — and the platform's
    asking-agent rule — key on, so a second name for the same thing cannot bind around a check.
    """
    from tai42_skeleton.app import instance

    if create.target_kind != "tool":
        return (create.target_kind, create.target_name)
    base = await _resolve_base_tool_name(create.target_name)
    if base in instance.app.agents.all_agents():
        return ("agent", base)
    return ("tool", base)


async def _effective_tool_names(candidate_body: PresetBody | None, agent_name: str) -> object:
    """The ``tool_names`` the target would run the agent with: the preset chain's bake, else the agent's own."""
    from tai42_skeleton.app import instance

    baked = await baked_closest_to_base(candidate_body, "tool_names", agent_name)
    if baked is not None:
        return baked
    return _agent_declared_tool_names(instance.app.agents.all_agents()[agent_name])


def _asker_line(asker: str, argument: str, missing: list[str]) -> str:
    return (
        f"{asker} (its {argument} include {CALLER_ASK_TOOL!r}) "
        f"but the route declares no {' and no '.join(missing)}: a caller-ask has no reply/resume path"
    )


async def _platform_target_lines(
    create: ConversationRouteCreate, candidate_body: PresetBody | None, owner: tuple[str, str]
) -> list[str]:
    """The platform's own bind rules for a route — the asking run's reply/resume rule, by resolution.

    A ``tool`` target that resolves to a registered agent whose effective ``tool_names`` include ``ask``, or to a
    model call whose ``tools``, as the target bakes them, name ``ask``, must carry both ``reply_expr`` (to map the
    run's question back to a reply) and ``resume_expr`` (to resume the paused run), or a caller-ask on the turn has
    no path back. Any other target carries no platform bind rule here. The refusal line names the agent or the model
    call; when the target is a preset over it, the preset too.
    """
    from tai42_skeleton.app import instance

    if create.target_kind != "tool":
        return []
    kind, name = owner
    if kind == "agent" and name in instance.app.agents.all_agents():
        missing = _ask_reply_resume_gaps(
            await _effective_tool_names(candidate_body, name),
            reply_expr=create.reply_expr,
            resume_expr=create.resume_expr,
        )
        if not missing:
            return []
        if create.target_name == name:
            return [_asker_line(f"agent {name!r} can ask its caller", "tool_names", missing)]
        return [
            _asker_line(
                f"preset {create.target_name!r} runs agent {name!r}, which can ask its caller", "tool_names", missing
            )
        ]
    if kind == "tool" and create.target_name != name and await _runs_model_call(name):
        missing = _ask_reply_resume_gaps(
            await baked_closest_to_base(candidate_body, "tools", name),
            reply_expr=create.reply_expr,
            resume_expr=create.resume_expr,
        )
        if missing:
            asker = f"preset {create.target_name!r} runs model call {name!r}, which can ask its caller"
            return [_asker_line(asker, "tools", missing)]
    return []


async def target_bind_refusal_lines(create: ConversationRouteCreate, candidate_body: PresetBody | None) -> list[str]:
    """The blocking refusal lines forbidding a route to bind its target — platform rules plus the owner's.

    Resolves the route's target to its registered owner, runs the platform's own rules (the
    asking-agent reply/resume rule, by resolution) plus the one validator registered for that owner,
    and returns the joined refusal lines (empty = allow). ``candidate_body`` is the target's stored
    body (a preset's body, or ``None`` when the target is not a preset); it lets the owner — and the
    platform rule — judge a not-yet-active version of the target. The target's existence is asserted before
    this runs, so a name with no live target is nothing to validate here.
    """
    from tai42_skeleton.app import instance

    owner = await _resolve_target_owner(create)
    lines = await _platform_target_lines(create, candidate_body, owner)
    validator = instance.app.target_validator(*owner)
    if validator is not None:
        lines = [*lines, *await validator(create, candidate_body)]
    return lines


async def active_target_candidate_body(target_kind: str, target_name: str) -> PresetBody | None:
    """The target's active stored body, or ``None`` when the target is not a preset.

    The candidate body the bind check judges on the create/import path (where the target's active
    version IS the candidate). A ``tool`` target that is a preset yields its active body; an agent
    target, a base tool, or a store-less deployment yields ``None``.
    """
    from tai42_skeleton.app import instance

    if target_kind != "tool" or not component_store_configured(SKELETON_COMPONENT):
        return None
    try:
        return await instance.app.presets.store.get_active_body(target_name)
    except PresetNotFoundError:
        return None
