"""A call's arguments checked and read before anything is written or run, and the loop's parts built from them.

Every refusal of the call's input is raised here, so the route and the tool face refuse alike. What the loop reads is
kept as :class:`LoopFields`, the call's fields with its texts rendered and ``response_format`` resolved: a pause stores
them and its resume builds the same loop again from them. What the call sets of its own is stored as it set it, and laid
over the installation's settings at each build.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from pydantic import BaseModel, ConfigDict
from tai42_contract.access_control import acting_principal
from tai42_contract.interactions import CallerAskNoLanding, binds_caller_ask, current_caller_ask_landing
from tai42_contract.presets import PresetSpec
from tai42_contract.retry import RetryLevel
from tai42_contract.sessions import EMPTY_INPUT_REFUSAL, input_is_empty
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.llm.call_model import chat_model_for_call
from tai42_kit.llm.checkpoint import (
    UnknownCheckpointProviderError,
    check_checkpoint_thread_name,
    checkpoint_provider,
)
from tai42_kit.llm.checkpoint.retention import ThreadRetention
from tai42_kit.llm.models import chat_build
from tai42_kit.llm.platform_tools import check_unique_tool_names
from tai42_kit.llm.settings import (
    ContextOverflowEffective,
    ContextOverflowOwn,
    ThreadRetentionOwn,
    llm_loop_settings,
    llm_provider_settings,
)
from tai42_kit.llm.structured import (
    InvalidResponseFormatError,
    StructuredOutputUnsupportedError,
    resolved_response_format,
    response_format_title,
)
from tai42_kit.llm.structured_rail import StructuredOutputRailMiddleware, structured_output_rail
from tai42_kit.utils.render import SchemaBodyError, render_templated_text, resolve_schema_body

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
from tai42_skeleton.operations.model_call.thread_store import CallThread, drive_retention, refuse_foreign_checkpoint
from tai42_skeleton.operations.model_call.tools import ModelTools, model_tools
from tai42_skeleton.settings.model_call import model_call_settings
from tai42_skeleton.tools.binding.errors import UnknownToolError, UnreachedToolError


class LoopFields(BaseModel):
    """The call's fields its loop and thread read: texts rendered, ``response_format`` and ``max_steps`` resolved."""

    model_config = ConfigDict(extra="forbid")

    llm_provider: str | None
    llm_kwargs: dict[str, Any]
    instructions: str
    response_format: dict[str, Any] | None
    tools: ToolsReach | None
    presets: list[PresetSpec]
    retry: RetryLevel
    stop_after_tools: list[str]
    structured_output_retries: int | None
    max_steps: int
    context_overflow: ContextOverflowOwn | None
    thread_retention: ThreadRetentionOwn | None
    system_content_kwargs: dict[str, Any] | None


@dataclass(frozen=True)
class LoopParts:
    """The loop's model, its tools, its structured rail and its context settings, built from its fields.

    ``provider`` is the one the model was built for: the fields', or the deployment's for a call that names none.
    ``summary_llm`` writes the summary of a long conversation; ``None`` where the context settings
    write no summary or name no model for it.
    """

    fields: LoopFields
    provider: str
    llm: BaseChatModel
    tools: ModelTools
    rail: StructuredOutputRailMiddleware | None
    context_overflow: ContextOverflowEffective
    summary_llm: BaseChatModel | None


@dataclass(frozen=True)
class PreparedCall:
    """A call ready to run: its loop's parts, its thread, whether it can pause and the input it writes."""

    parts: LoopParts
    thread: CallThread | None
    can_pause: bool
    input: CheckedInput


def _with_model(provider: str, llm_kwargs: dict[str, Any], model: str) -> dict[str, Any]:
    """``llm_kwargs`` of a ``provider`` model with ``model`` in place of the one they name."""
    names = chat_build(provider).setting_names("model")
    others = {name: value for name, value in llm_kwargs.items() if name not in names}
    # A provider may take the model's name in here too.
    if nested := others.get("model_kwargs"):
        others["model_kwargs"] = {name: value for name, value in nested.items() if name not in names}
    return {**others, "model": model}


async def build_loop_parts(fields: LoopFields) -> LoopParts:
    """The model, the tools, the rail, the context settings and the summary's own model of ``fields``.

    Two names the loop would bind as one raise, and so do own context settings that break a rule of theirs.
    """
    context_overflow = ContextOverflowEffective.of(fields.context_overflow)
    retries = fields.structured_output_retries
    provider, llm = await chat_model_for_call(fields.llm_provider, fields.llm_kwargs)
    summary_llm = None
    summarizes = "summarization" in context_overflow.context_overflow.methods
    if summarizes and (summary_name := context_overflow.summarization.model):
        _, summary_llm = await chat_model_for_call(provider, _with_model(provider, fields.llm_kwargs, summary_name))
    tools = await model_tools(fields.tools, fields.presets, fields.retry)
    rail = (
        structured_output_rail(
            llm,
            provider,
            fields.response_format,
            binds_tools=bool(tools.handles),
            retries=llm_loop_settings().structured_output_retries if retries is None else retries,
        )
        if fields.response_format is not None
        else None
    )
    check_unique_tool_names([*tools.names, *(rail.tool_names if rail is not None else [])])
    return LoopParts(
        fields=fields,
        provider=provider,
        llm=llm,
        tools=tools,
        rail=rail,
        context_overflow=context_overflow,
        summary_llm=summary_llm,
    )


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


async def _with_summary_prompt_rendered(own: ContextOverflowOwn | None) -> ContextOverflowOwn | None:
    """``own`` with its summary prompt rendered, so a resume does not depend on a stored template."""
    if own is None or own.summarization is None:
        return own
    given: TemplatedText | None = dict(own.summarization)["summary_prompt"]
    if given is None:
        return own
    text = await _rendered("context_overflow.summarization.summary_prompt", given)
    # The loop renders the prompt it is given: as a value of that render, never its source, the text stays as it is.
    prompt = TemplatedText(content="{{ text }}", kwargs={"text": text})
    return own.model_copy(update={"summarization": own.summarization.model_copy(update={"summary_prompt": prompt})})


def _refuse_unbound_stops(stops: Sequence[str], bound: Sequence[str]) -> None:
    """Refuse a stop after a tool the call does not bind."""
    for name in stops:
        if name not in bound:
            raise BadRequestError(f"stop_after_tools names {name!r}, which is no tool or preset of this call")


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


def _call_thread(
    arguments: ModelCallArguments, pausable: bool, retention: ThreadRetention | None
) -> tuple[CallThread | None, bool]:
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
            retention=retention,
        )
    else:
        thread = CallThread(
            provider=provider, stored_name=minted_thread_name(principal), given=None, retention=retention
        )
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
    if arguments.stop_after_tools and arguments.response_format is not None:
        raise BadRequestError(
            "stop_after_tools cannot stand beside response_format: a turn that ends on a tool has no answer to shape"
        )
    fields = LoopFields(
        llm_provider=arguments.llm_provider,
        llm_kwargs=dict(arguments.llm_kwargs or {}),
        instructions=await _rendered("instructions", arguments.instructions)
        if arguments.instructions is not None
        else "",
        response_format=await _resolved_response_format(arguments),
        tools=arguments.tools,
        presets=list(arguments.presets or []),
        retry=arguments.retry,
        stop_after_tools=list(arguments.stop_after_tools or []),
        structured_output_retries=arguments.structured_output_retries,
        max_steps=arguments.max_steps or model_call_settings().default_max_steps,
        context_overflow=await _with_summary_prompt_rendered(arguments.context_overflow),
        thread_retention=arguments.thread_retention,
        system_content_kwargs=arguments.system_content_kwargs,
    )
    try:
        parts = await build_loop_parts(fields)
        retention = drive_retention(fields.thread_retention)
    except UnreachedToolError:
        raise
    except UnknownToolError as exc:
        raise UnreachedToolError(exc.tool_name) from exc
    except (ValueError, StructuredOutputUnsupportedError) as exc:
        raise BadRequestError(str(exc)) from exc
    _refuse_unbound_stops(fields.stop_after_tools, parts.tools.names)
    thread, can_pause = _call_thread(arguments, parts.tools.pausable, retention)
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
