"""Agent registration engine — the impl body behind the ``app.agents`` facet.

Owns the live agent instances and the synthesized per-agent ``run`` tool. The
lifecycle calls :meth:`reset` on every start/reload so a dropped agent doesn't
linger; the importer then re-fires each agents-module's decorator.
"""

import copy
import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, TypeVar, cast

from makefun import create_function
from pydantic import BaseModel, SkipValidation
from pydantic_core import PydanticUndefined
from tai42_contract.agent import Agent
from tai42_contract.interactions import (
    RunTerminalFailed,
    binds_caller_ask,
    caller_ask_no_landing_outcome,
    current_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.utils.data import makefun_func_name
from tai42_kit.utils.unset import UNSET, without_unset

from tai42_skeleton.agent.session_thread import get_agent_session_thread
from tai42_skeleton.agent.thread_reservation import (
    ReservedThreadNamespaceError,
    run_kwargs_from_tool_input,
)
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.tools.binding.secret_tool import _SecretRevealingTool

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP

logger = logging.getLogger(__name__)

_AgentT = TypeVar("_AgentT", bound=Agent)

# The output schema advertised for every synthesized agent run tool. ``result``
# is intentionally unconstrained (an agent returns free-form text OR a structured
# dict); ``x-fastmcp-wrap-result`` tells FastMCP to wrap the return as
# ``{"result": <value>}`` in ``structuredContent`` and the client to unwrap it, so
# a scalar (text) return surfaces in ``result.data`` instead of only ``content``.
_AGENT_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"result": {"title": "Result"}},
    "x-fastmcp-wrap-result": True,
}


def _run_tool_signature(tool_input: type[BaseModel]) -> inspect.Signature:
    """A keyword-only signature binding ``tool_input``'s fields, which leaves validation to the model.

    Each field becomes a keyword-only parameter annotated ``Annotated[<field annotation>, <a copy
    of the field's FieldInfo with its default cleared>, SkipValidation]``. The FieldInfo copy
    keeps every schema-affecting attribute (description, constraints, alias, title, examples), so
    a schema derived from the signature shows the field as the model does and an aliased field
    binds under its alias; ``SkipValidation`` passes each value through as given, because the
    model's own validators and model validators only run on the whole model, which the body
    validates once. A required field gets no parameter default; an optional field defaults to
    :data:`~tai42_kit.utils.unset.UNSET`, the omitted-value marker the body strips before
    validation. Extensions derive their branch schema from this signature, so it carries the
    agent's real input contract.
    """
    params: list[inspect.Parameter] = []
    for field_name, field_info in tool_input.model_fields.items():
        stripped = copy.deepcopy(field_info)
        stripped.default = PydanticUndefined
        stripped.default_factory = None
        annotation = Annotated[field_info.annotation, stripped, SkipValidation]
        if field_info.is_required():
            params.append(inspect.Parameter(field_name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation))
        else:
            params.append(
                inspect.Parameter(field_name, inspect.Parameter.KEYWORD_ONLY, annotation=annotation, default=UNSET)
            )
    return inspect.Signature(params, return_annotation=Any)


class AgentBinding:
    """Registers agents, keeps their live instances, and binds their run tools."""

    def __init__(self, app: "TaiMCP") -> None:
        """Bind to ``app`` and start with an empty agent registry."""
        self._app = app
        self._agents: dict[str, Agent] = {}

    def reset(self) -> None:
        """Drop every registered agent (start/reload re-imports their modules)."""
        self._agents = {}

    def agent(
        self, name: str, tags: set[str] | None = None, meta: dict[str, Any] | None = None
    ) -> Callable[[type[_AgentT]], type[_AgentT]]:
        """Register an :class:`Agent` subclass under ``name`` and synthesize its JSON ``run`` tool.

        Fires when an ``agents:``-listed module imports. Gates the agent via the
        manifest ``agents:`` section (NOT the tools namespace), instantiates and
        stores it for in-process ``get_agent(name).astream(...)``, and
        auto-registers a ``run`` tool whose signature == the agent's ``ToolInput``
        and whose body drives ``run`` to its final value.

        ``tags`` are the run tool's native tags. ``meta`` is generic registration
        metadata threaded onto the same constructed object (naming no consumer concept,
        exactly as ``tags`` threads) — an agent registers as a prebuilt ``FunctionTool``
        and the bind path takes that object as-is (kwargs are NOT forwarded for a prebuilt
        tool), so both must ride on the constructed object, set here at the only effective
        site (the run-tool ``FunctionTool`` constructor). The run tool's pause declaration
        comes from the class attribute ``parks`` alone: a ``meta`` carrying
        ``TOOL_META_PAUSES`` is refused.

        Enforces the ``preset_bakeable_fields`` invariant at registration: every
        declared name must be a real ``ToolInput`` field. A stray name could never
        pass the preset route's unknown-field check, so it would be a silently dead
        declaration — this raises loudly instead.

        Returns the class unchanged, so the decorated symbol keeps its concrete
        subclass type.
        """

        def decorator(agent_cls: type[_AgentT]) -> type[_AgentT]:
            manifest = self._app._manifest
            if not manifest:
                return agent_cls
            if not manifest.should_include_agent(name, agent_cls.__module__):
                return agent_cls

            # The registry is reset on every start/reload, so a name already
            # present within one boot is a genuine collision (two modules
            # registering the same agent) — fail loud rather than last-write-win.
            if name in self._agents:
                raise TaiValidationError(f"Agent '{name}' is already registered.")

            # Every ``preset_bakeable_fields`` name must be a real ``ToolInput``
            # field: a stray name could never pass the preset route's unknown-field
            # check, so it would be a silently dead declaration. Reject it loudly
            # here rather than let it lie dormant.
            stray = set(agent_cls.preset_bakeable_fields) - set(agent_cls.ToolInput.model_fields)
            if stray:
                raise RuntimeError(
                    f"Agent '{name}' declares preset_bakeable_fields not on its ToolInput: {sorted(stray)}."
                )

            if meta is not None and TOOL_META_PAUSES in meta:
                raise ValueError(
                    f"agent {name!r}: declare that the agent can pause with the class attribute 'parks', "
                    f"not with meta[{TOOL_META_PAUSES!r}]"
                )

            instance: Agent = agent_cls()
            self._agents[name] = instance
            self._register_agent_tool(name, agent_cls.__module__, tags, meta)
            return agent_cls

        return decorator

    def get_agent(self, name: str) -> Agent:
        """Return the live agent registered under ``name``; raises ``RuntimeError`` when there is none."""
        agent = self._agents.get(name)
        if agent is None:
            raise RuntimeError(f"No such agent: {name}.")
        return agent

    def all_agents(self) -> dict[str, Agent]:
        """Every registered agent keyed by registration name.

        A shallow copy, so a caller iterating the result cannot mutate the live
        registry. The API agents surface reads this to list agents alongside the
        per-agent ``run`` tool the same registration synthesized.
        """
        return dict(self._agents)

    def _register_agent_tool(
        self, name: str, module: str, tags: set[str] | None = None, meta: dict[str, Any] | None = None
    ) -> None:
        """Build + bind the JSON ``run`` tool for a registered agent.

        The tool advertises the agent's ``ToolInput`` schema (live ``tools=`` is
        deliberately absent — API-only via ``astream``). The body sees EXACTLY the
        caller-supplied argument keys — the optional parameters the caller omitted
        arrive as the :data:`~tai42_kit.utils.unset.UNSET` marker and are stripped, so
        ``model_fields_set`` after ``model_validate`` reflects only what was passed.
        An explicit ``None`` on a field whose advertised schema default is ``null`` is
        stripped the same way (treated as unset): a transformed-tool caller fills every
        omitted optional argument with the schema default before forwarding, so a ``null``
        default arrives as an explicit ``None`` indistinguishable from omission. A field
        whose default is NOT ``null`` keeps an explicit ``None`` as a real value. The set
        fields then map to ``run`` kwargs through the shared reservation seam (the
        agent's ``from_tool_input``, which forwards set fields only, plus the
        ``bridge:`` thread refusal) and returns ``run``'s final value (drained per
        the terminal rule inside the agent's own ``run``). A non-JSON ``ToolInput``
        field fails loudly here at ``model_json_schema()`` time.

        The body presents a concrete per-field signature (:func:`_run_tool_signature`)
        so a wrapper/transformer extension can compose its branch schema over a real
        signature; the tool binds through the shared extension-capable path
        (``bind_tool_func``), which mints a branch per attached extension combo. The
        base itself is registered as a prebuilt ``FunctionTool`` whose advertised
        ``parameters`` is set explicitly to the model's JSON schema — exact by
        construction — while the concrete signature exists FOR the branch composition,
        not for base-schema derivation. The signature binds the arguments and validates
        none of them, so the body's ``model_validate`` is the one validation of the input
        at every door, the model's aliases, validators and model validators included.
        """
        agent = self._agents[name]
        tool_input = agent.ToolInput
        run_meta = {**(meta or {}), TOOL_META_PAUSES: True} if agent.parks else meta

        signature = _run_tool_signature(tool_input)

        # Fields whose default is ``None`` (advertised as a ``null`` default), by field name as
        # the arguments arrive. A transformed-tool caller (a preset is a fastmcp transformed
        # tool) fills every omitted optional argument with the schema default before
        # forwarding, so these arrive as an explicit ``None`` even when the caller passed
        # nothing — indistinguishable from omission and stripped alongside the ``UNSET`` marker
        # below. A field whose default is NOT ``null`` keeps an explicit ``None`` (there it is a
        # real, caller-chosen value). Computed once per binding; the closure only reads it.
        null_default_fields = frozenset(
            field_name for field_name, field_info in tool_input.model_fields.items() if field_info.default is None
        )
        # The arguments arrive keyed by field name, whatever key the caller bound them by. Each is
        # handed to the model under its string validation alias where it has one, the key the
        # advertised schema names it by, so a refusal names the argument as the schema does. A
        # field aliased otherwise (``AliasChoices``, ``AliasPath``) is validated by its name.
        input_keys = {
            field_name: field_info.validation_alias if isinstance(field_info.validation_alias, str) else field_name
            for field_name, field_info in tool_input.model_fields.items()
        }

        async def run_impl(**arguments: Any) -> Any:
            supplied = {
                input_keys[key]: value
                for key, value in without_unset(arguments).items()
                if not (value is None and key in null_default_fields)
            }
            validated = tool_input.model_validate(supplied, by_name=True)
            run_kwargs = run_kwargs_from_tool_input(agent, validated)
            # FAIL FAST where the run's tool set is EXACT (the preset transform has already filled
            # every omitted argument): if the run WILL bind the caller-ask tool and the door that
            # started it declared NO caller-ask landing, fail as the typed run failure before
            # ``agent.run`` — so no tool side effect happens. This ONE site covers the tool-turn door
            # for a direct agent target, a preset over an agent, and any nested dispatch; a door that
            # declared nothing makes no claim and nothing is refused.
            landing = current_caller_ask_landing()
            if (
                landing is not None
                and not landing.can_land
                and binds_caller_ask(run_kwargs.get("tool_names", agent.tool_names))
            ):
                raise RunTerminalFailed(caller_ask_no_landing_outcome(landing.label))
            # Thread the ambient in-process session thread onto the run when one is deposited
            # and the caller pinned no thread of its own — so an out-of-band in-process
            # driver can carry an agent's memory across successive runs without the run
            # tool advertising a thread parameter. The deposit is a caller-external
            # steering vector like any thread id, so a ``bridge:`` deposit is refused.
            # Absent a deposit this is a no-op and the run addresses its own memory.
            #
            # "Caller pinned" covers EVERY spelling a thread can arrive in: the contract's
            # ``thread_id`` kwarg AND every thread id the agent reports its run kwargs address
            # (``addressed_memory``). A checkpoint-only pin is not a thread pin.
            session_thread = get_agent_session_thread()
            caller_pinned_thread = "thread_id" in run_kwargs or bool(
                type(agent).addressed_memory(run_kwargs).thread_ids
            )
            if session_thread is not None and not caller_pinned_thread:
                # Function-local: the conversations package imports this module.
                from tai42_skeleton.conversations.thread_ids import BRIDGE_THREAD_PREFIX

                if session_thread.startswith(BRIDGE_THREAD_PREFIX):
                    raise ReservedThreadNamespaceError(
                        f"thread_id may not use the reserved {BRIDGE_THREAD_PREFIX!r} namespace"
                    )
                run_kwargs["thread_id"] = session_thread
            # A parked run leaves ``Agent.run`` as a ``SuspendedInteraction`` typed value, and a
            # terminal leaves it as its plain answer. The run tool-face passes BOTH through
            # unchanged: a park is recognized by TYPE downstream, and a returned value is never
            # inspected for a status key — so an agent whose own answer is a dict carrying a
            # ``status`` is delivered as the SUCCESS it is.
            return await self.get_agent(name).run(**run_kwargs)

        # makefun's ``func_impl`` is typed ``Callable[[Any], Any]`` but it accepts
        # any callable (it drives the separate ``signature`` above); the ``**arguments``
        # impl is valid at runtime.
        impl = create_function(
            signature,
            cast(Callable[[Any], Any], run_impl),
            func_name=makefun_func_name(name),
            module_name=module,
            doc=agent.tool_description,
        )
        # Built as the platform's MCP-facing surface class, as every function tool is, so a
        # park rides the MCP wire as the reserved park marker and reaches an in-process preset
        # dispatch as the typed sentinel, whatever the advertised output schema.
        run_tool = _SecretRevealingTool(
            name=name,
            description=agent.tool_description,
            parameters=tool_input.model_json_schema(),
            fn=impl,
            # The body returns ``Any`` — free-form text (no ``response_format``) or a
            # structured dict — so FastMCP derives no output schema and a scalar
            # (text) return would reach the caller only as unstructured ``content``,
            # never ``structuredContent``/``result.data`` (a dict return already
            # populates it). Advertise a permissive wrap schema so EVERY agent run
            # surfaces its result in ``result.data`` like any typed tool: the server
            # wraps the return as ``{"result": <value>}`` and the client unwraps it
            # back (a string stays a string, a dict stays a dict).
            output_schema=_AGENT_RESULT_SCHEMA,
            # Native tags declared at ``@app.agents.agent(...)``. The prebuilt tool is
            # registered as-is (bind drops kwargs for a prebuilt object), so this
            # constructor is the ONLY effective place tags can be set.
            tags=tags or set(),
            # Generic registration metadata threaded the same way as ``tags``; a
            # registrant attaches any generic meta key here (e.g. a crash-resume flag). An
            # agent that ``parks`` declares its run tool pausing here, so the pause registry
            # covers the run tool, its branches and any preset over it.
            meta=run_meta,
        )
        # Bind through the shared extension-capable path: the base registers as this
        # prebuilt ``FunctionTool`` (advertised schema exact by construction) and one
        # branch is minted per attached extension combo, composed over the concrete
        # signature. The optional parameters default to the non-serializable
        # ``UNSET`` marker, so any JSON-schema derivation over this signature emits
        # a benign ``PydanticJsonSchemaWarning`` (excluding the sentinel default) — a
        # narrow ``filterwarnings`` ignore in ``pyproject.toml`` keeps the intended
        # omission from tripping the warnings-as-error test policy.
        self._app._tool_binding.bind_tool_func(name=name)(run_tool)
