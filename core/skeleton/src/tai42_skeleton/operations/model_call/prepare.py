"""A call's arguments checked and read before anything is written or run, and the loop's parts built from them.

Every refusal of the call's input is raised here, so the route and the tool face refuse alike. What the loop reads is
kept as :class:`LoopFields`, the call's fields with ``instructions`` rendered and ``response_format`` resolved: a pause
stores them and its resume builds the same loop again from them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict
from tai42_contract.interactions import CallerAskNoLanding, binds_caller_ask, current_caller_ask_landing
from tai42_contract.presets import PresetSpec
from tai42_contract.sessions import EMPTY_INPUT_REFUSAL, input_is_empty
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.llm.call_model import chat_model_for_call
from tai42_kit.llm.checkpoint import (
    UnknownCheckpointProviderError,
    check_checkpoint_thread_name,
    checkpoint_provider,
)
from tai42_kit.llm.platform_tools import check_unique_tool_names
from tai42_kit.llm.settings import llm_provider_settings
from tai42_kit.llm.structured import (
    InvalidResponseFormatError,
    StructuredOutputUnsupportedError,
    resolved_response_format,
    response_format_title,
)
from tai42_kit.llm.structured_rail import StructuredOutputRailMiddleware, structured_output_rail
from tai42_kit.llm.tools_on_demand import CALL_TOOL_NAME, TOOL_SEARCH_NAME
from tai42_kit.utils.render import SchemaBodyError, render_templated_text, resolve_schema_body

from tai42_skeleton.access_control.user import acting_principal
from tai42_skeleton.operations.errors import BadRequestError, OperationFailedError
from tai42_skeleton.operations.model_call.content import (
    CheckedInput,
    check_input,
    refuse_unseen_line,
    refuse_unsent_image_links,
)
from tai42_skeleton.operations.model_call.errors import CallerAskRefusedError
from tai42_skeleton.operations.model_call.input import ModelCallArguments, ModelCallInputBody, ToolsReach
from tai42_skeleton.operations.model_call.names import minted_thread_name, stored_thread_name
from tai42_skeleton.operations.model_call.pause.index import pause_index_configured
from tai42_skeleton.operations.model_call.thread_store import CallThread, refuse_foreign_checkpoint
from tai42_skeleton.operations.model_call.tools import ModelTools, model_tools
from tai42_skeleton.settings.model_call import model_call_settings
from tai42_skeleton.tools.binding.errors import UnknownToolError


class LoopFields(BaseModel):
    """The call's fields the loop reads: ``instructions`` rendered, ``response_format`` resolved, bounds resolved."""

    model_config = ConfigDict(extra="forbid")

    llm_provider: str | None
    llm_kwargs: dict[str, Any]
    instructions: str
    response_format: dict[str, Any] | None
    tools: ToolsReach | None
    presets: list[PresetSpec]
    max_steps: int
    system_content_kwargs: dict[str, Any] | None


@dataclass(frozen=True)
class LoopParts:
    """The loop's model, its tools and its structured rail, built from its fields.

    ``provider`` is the one the model was built for: the fields', or the deployment's for a call that names none.
    """

    fields: LoopFields
    provider: str
    llm: BaseChatModel
    tools: ModelTools
    rail: StructuredOutputRailMiddleware | None


@dataclass(frozen=True)
class PreparedCall:
    """A call ready to run: its loop's parts, its thread, whether it can pause and the input it writes."""

    parts: LoopParts
    thread: CallThread | None
    can_pause: bool
    input: CheckedInput


async def build_loop_parts(fields: LoopFields) -> LoopParts:
    """The model, the tools and the rail of ``fields``; two names the loop would bind as one raise."""
    provider, llm = await chat_model_for_call(fields.llm_provider, fields.llm_kwargs)
    tools = await model_tools(fields.tools, fields.presets)
    rail = structured_output_rail(llm, provider, fields.response_format) if fields.response_format is not None else None
    check_unique_tool_names(
        [
            *tools.names,
            *([TOOL_SEARCH_NAME, CALL_TOOL_NAME] if tools.entries else []),
            *(rail.tool_names if rail is not None else []),
        ]
    )
    return LoopParts(fields=fields, provider=provider, llm=llm, tools=tools, rail=rail)


def _refuse_threadless(arguments: ModelCallArguments, given: ModelCallInputBody) -> None:
    """Refuse a thread-bound field given without a thread, and an unseen line that cannot be written into one."""
    if arguments.thread is None:
        for name, value in (
            ("unseen", given.unseen),
            ("checkpoint", arguments.checkpoint),
            ("checkpoint_provider", arguments.checkpoint_provider),
        ):
            if value:
                raise BadRequestError(f"{name} needs a thread")
    for index, line in enumerate(given.unseen):
        refuse_unseen_line(index, line)


async def _rendered(field: str, text: TemplatedText) -> str:
    try:
        return await render_templated_text(text)
    except TemplateRenderError as exc:
        raise BadRequestError(f"{field} {exc}") from exc


async def _input_text(given: ModelCallInputBody) -> str | None:
    """The input's text, rendered; an input left with neither a text nor an attachment is refused."""
    text = await _rendered("input.text", given.text) if isinstance(given.text, TemplatedText) else given.text
    if input_is_empty(text, given.attachments):
        raise BadRequestError(EMPTY_INPUT_REFUSAL)
    return text


async def _resolved_response_format(arguments: ModelCallArguments) -> dict[str, Any] | None:
    try:
        body = await resolve_schema_body("response_format", arguments.response_format)
    except SchemaBodyError as exc:
        raise BadRequestError(str(exc)) from exc
    if body is None:
        return None
    try:
        resolved = resolved_response_format(body)
        response_format_title(resolved)
    except InvalidResponseFormatError as exc:
        raise BadRequestError(str(exc)) from exc
    return body


def _call_thread(arguments: ModelCallArguments, pausable: bool) -> tuple[CallThread | None, bool]:
    """The thread the call runs on, and whether the call can pause there.

    The thread is the caller's, else one minted where a tool of the call's reach may pause and the thread can. A
    thread whose name its store cannot keep refuses the call before anything is written.
    """
    provider = arguments.checkpoint_provider or llm_provider_settings().checkpoint
    if arguments.checkpoint_provider is not None:
        try:
            checkpoint_provider(provider)
        except UnknownCheckpointProviderError as exc:
            raise BadRequestError(str(exc)) from exc
    principal = acting_principal()
    if principal is None:
        if arguments.thread is not None:
            raise OperationFailedError("a model call's thread is its acting principal's, and none is bound")
        return None, False
    if arguments.thread is not None:
        thread = CallThread(
            provider=provider,
            stored_name=stored_thread_name(principal, arguments.thread),
            given=arguments.thread,
            checkpoint=arguments.checkpoint,
        )
    else:
        thread = CallThread(provider=provider, stored_name=minted_thread_name(principal), given=None)
    can_pause = thread.can_pause() and pause_index_configured()
    if thread.minted and not (pausable and can_pause):
        return None, False
    check_checkpoint_thread_name(thread.provider, thread.stored_name)
    return thread, can_pause


def refuse_caller_ask_without_landing(tools: ToolsReach | None) -> None:
    """End the call at its start where its ``tools`` name ``ask`` and the declaration in force says it cannot land."""
    landing = current_caller_ask_landing()
    if binds_caller_ask(tools) and landing is not None and not landing.can_land:
        raise CallerAskRefusedError(str(CallerAskNoLanding(landing.label)))


async def prepare_call(arguments: ModelCallArguments) -> PreparedCall:
    """Check and read ``arguments``; every refusal of the call's input is raised before anything is written."""
    given = arguments.input or ModelCallInputBody()
    text = await _input_text(given)
    _refuse_threadless(arguments, given)
    fields = LoopFields(
        llm_provider=arguments.llm_provider,
        llm_kwargs=dict(arguments.llm_kwargs or {}),
        instructions=await _rendered("instructions", arguments.instructions)
        if arguments.instructions is not None
        else "",
        response_format=await _resolved_response_format(arguments),
        tools=arguments.tools,
        presets=list(arguments.presets or []),
        max_steps=arguments.max_steps or model_call_settings().default_max_steps,
        system_content_kwargs=arguments.system_content_kwargs,
    )
    try:
        parts = await build_loop_parts(fields)
    except UnknownToolError as exc:
        raise BadRequestError(f"unknown tool {exc.tool_name}") from exc
    except (ValueError, StructuredOutputUnsupportedError) as exc:
        raise BadRequestError(str(exc)) from exc
    thread, can_pause = _call_thread(arguments, parts.tools.pausable)
    refuse_caller_ask_without_landing(arguments.tools)
    if thread is not None:
        await refuse_foreign_checkpoint(thread)
    refuse_unsent_image_links(given, parts.provider)
    checked = await check_input(given, text, arguments.user_content_kwargs)
    return PreparedCall(parts=parts, thread=thread, can_pause=can_pause, input=checked)


__all__ = [
    "LoopFields",
    "LoopParts",
    "PreparedCall",
    "build_loop_parts",
    "prepare_call",
    "refuse_caller_ask_without_landing",
]
