"""``tai model call`` — call a model with a prompt, tools, an answer schema and a thread it remembers.

Each attached file is uploaded through ``POST /api/media`` first, then ``POST /api/model-call`` is read as its event
stream. ``--stream`` prints each event as it comes, one readable line ``<event> <summary>`` (under ``--json`` each
frame's JSON line); otherwise the ``result`` frame's answer (text as it is, a structured answer as JSON, a null answer
as nothing) or a paused run's ``pause`` is printed, and ``--json`` prints the frame's whole object. A stream's ``error``
message is printed as the server wrote it and exits non-zero; a pause is no failure.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Annotated, Any, Final

import click
import typer
from tai42_contract.retry import RetryLevel

from tai42_cli.client import ApiClient
from tai42_cli.commands._common import (
    app_context,
    compact,
    covers,
    load_json_object_arg,
    parse_json_value_or_file,
    print_frame,
    read_bytes_file,
    read_text_file,
    upload_media,
)
from tai42_cli.commands._retry_option import RETRY_HELP
from tai42_cli.commands._session_event_lines import SESSION_MESSAGE_ENDS, SessionEventLines, event_line_start
from tai42_cli.render import one_line, print_json, render_json, write_text

app = typer.Typer(name="model", help="Call a model.", no_args_is_help=True)

#: The attachments handed on as an image by its URL; any other ``--attach`` is a file to upload.
_URL_PREFIXES: Final = ("http://", "https://", "data:")

#: The frames that end the route's stream.
_ENDS: Final = frozenset({"result", "error"})

#: A step that calls tools sends its text as deltas and no final of its own, so its tool call ends the message.
_MESSAGE_ENDS: Final = SESSION_MESSAGE_ENDS | {"tool.call"}

_JSON_OR_FILE = "a JSON value, or @<file> to read it from a file"


def _json_flag(value: str | None, *, param_hint: str) -> Any:
    return None if value is None else parse_json_value_or_file(value, param_hint=param_hint)


def _instructions(value: str | None) -> dict[str, str] | None:
    """The system prompt as inline content: the text given, or the file ``@<path>`` names."""
    if value is None:
        return None
    text = read_text_file(value[1:], param_hint="--instructions") if value.startswith("@") else value
    return {"content": text}


def _request_body(input_file: str | None, fields: dict[str, Any], input_fields: dict[str, Any]) -> dict[str, Any]:
    """The route's body: the ``--input-file`` object, each flag given taking its field's place."""
    body = load_json_object_arg(None, input_file, param_hint="--input", file_param_hint="--input-file") or {}
    body.update(fields)
    if input_fields:
        given = body.get("input") or {}
        if not isinstance(given, dict):
            raise typer.BadParameter("its input must be a JSON object", param_hint="--input-file")
        body["input"] = {**given, **input_fields}
    return body


def _attachments(client: ApiClient, given: list[str], files: dict[int, tuple[str, bytes]]) -> list[Any]:
    """Each ``--attach`` in its order: a file's media id once uploaded, a URL as ``{url}``."""
    return [
        upload_media(client, files[index]) if index in files else {"url": value} for index, value in enumerate(given)
    ]


def _print_readable(lines: SessionEventLines, event: str | None, payload: Any) -> None:
    """One frame as its readable line; an ``error`` ends the open line alone, its message printed by its caller."""
    if event == "error":
        write_text(lines.end_open_line(), nl=False)
    elif event == "result":
        write_text(f"{lines.end_open_line()}result run_id={one_line(str(payload['run_id']))}")
        if "pause" in payload:
            write_text(json.dumps(payload["pause"], ensure_ascii=False))
    else:
        frame = {"event": event, "data": payload}
        write_text(lines.print_of(frame, columns=shutil.get_terminal_size().columns), nl=False)


def _print_result(result: dict[str, Any], *, json_output: bool) -> None:
    """The answer as text or JSON, nothing where it is null, or the pause as JSON; under ``--json`` the whole result."""
    if json_output:
        print_json(result)
    elif "pause" in result:
        write_text(render_json(result["pause"]))
    elif isinstance(result["answer"], str):
        write_text(result["answer"])
    elif result["answer"] is not None:
        write_text(render_json(result["answer"]))


@app.command("call")
@covers(("POST", "/api/model-call"), ("POST", "/api/media"))
def call_model(
    ctx: typer.Context,
    text: Annotated[
        str | None, typer.Argument(help="The words the model reads; optional where an --attach is given.")
    ] = None,
    instructions: Annotated[
        str | None, typer.Option("--instructions", help="The system prompt, or @<file> to read it from a file.")
    ] = None,
    tool: Annotated[
        list[str] | None,
        typer.Option("--tool", help="A tool the model may call, by name or trailing-* pattern; repeatable."),
    ] = None,
    presets: Annotated[
        str | None, typer.Option("--presets", help=f"The presets exposed to the model as tools: {_JSON_OR_FILE}.")
    ] = None,
    stop_after_tool: Annotated[
        list[str] | None,
        typer.Option(
            "--stop-after-tool",
            help="A tool or preset of this call, by name, after which the turn ends with no answer from the model, "
            "unless it failed or a tool not named so was called beside it; repeatable.",
        ),
    ] = None,
    retry: Annotated[
        RetryLevel | None, typer.Option("--retry", help=f"For each tool call the model makes. {RETRY_HELP}")
    ] = None,
    attach: Annotated[
        list[str] | None,
        typer.Option(
            "--attach",
            help="An image or a document to upload and attach, or an image by its http(s) URL or data: URI; "
            "repeatable.",
        ),
    ] = None,
    response_format: Annotated[
        str | None,
        typer.Option("--response-format", help=f"The answer's JSON Schema, or a stored schema: {_JSON_OR_FILE}."),
    ] = None,
    structured_output_retries: Annotated[
        int | None,
        typer.Option(
            "--structured-output-retries",
            help="How many times the model is asked again after an answer that does not match the response format.",
        ),
    ] = None,
    llm_provider: Annotated[str | None, typer.Option("--llm-provider", help="The model provider.")] = None,
    llm_kwargs: Annotated[
        str | None, typer.Option("--llm-kwargs", help=f"The model's settings as a JSON object: {_JSON_OR_FILE}.")
    ] = None,
    max_steps: Annotated[int | None, typer.Option("--max-steps", help="This call's step bound.")] = None,
    context_overflow: Annotated[
        str | None,
        typer.Option(
            "--context-overflow",
            help=f"How this call shortens a long conversation, as a JSON object: {_JSON_OR_FILE}.",
        ),
    ] = None,
    thread: Annotated[
        str | None, typer.Option("--thread", help="The conversation the call continues and adds to.")
    ] = None,
    checkpoint: Annotated[
        str | None, typer.Option("--checkpoint", help="The checkpoint of the thread the call continues from.")
    ] = None,
    checkpoint_provider: Annotated[
        str | None, typer.Option("--checkpoint-provider", help="The checkpoint provider the thread lives on.")
    ] = None,
    thread_retention: Annotated[
        str | None,
        typer.Option(
            "--thread-retention", help=f"How long the call's thread is kept, as a JSON object: {_JSON_OR_FILE}."
        ),
    ] = None,
    unseen: Annotated[
        str | None,
        typer.Option(
            "--unseen", help=f"The lines of the conversation the model has not seen, oldest first: {_JSON_OR_FILE}."
        ),
    ] = None,
    system_content: Annotated[
        str | None,
        typer.Option("--system-content", help=f"Keys merged onto the system message's text block: {_JSON_OR_FILE}."),
    ] = None,
    user_content: Annotated[
        str | None,
        typer.Option("--user-content", help=f"Keys merged onto the input's text block: {_JSON_OR_FILE}."),
    ] = None,
    input_file: Annotated[
        str | None,
        typer.Option(
            "--input-file",
            help="The whole request body as a JSON object, from a file or '-' for stdin; a flag given beside it "
            "takes its field's place.",
        ),
    ] = None,
    stream: Annotated[bool, typer.Option("--stream", help="Print each event of the run as it comes.")] = False,
) -> None:
    r"""Call a model with a prompt, optional tools, an optional answer schema and an optional thread it remembers.

    Example: ``tai model call "what is in this?" --attach ./shot.png \
    --thread notes``
    """
    ctx_obj = app_context(ctx)
    given_attachments = attach or []
    files = {
        index: (Path(value).name, read_bytes_file(value, param_hint="--attach"))
        for index, value in enumerate(given_attachments)
        if not value.startswith(_URL_PREFIXES)
    }
    fields = compact(
        {
            "instructions": _instructions(instructions),
            "tools": tool or None,
            "presets": _json_flag(presets, param_hint="--presets"),
            "stop_after_tools": stop_after_tool or None,
            "retry": None if retry is None else retry.value,
            "response_format": _json_flag(response_format, param_hint="--response-format"),
            "structured_output_retries": structured_output_retries,
            "llm_provider": llm_provider,
            "llm_kwargs": _json_flag(llm_kwargs, param_hint="--llm-kwargs"),
            "max_steps": max_steps,
            "context_overflow": _json_flag(context_overflow, param_hint="--context-overflow"),
            "thread": thread,
            "checkpoint": checkpoint,
            "checkpoint_provider": checkpoint_provider,
            "thread_retention": _json_flag(thread_retention, param_hint="--thread-retention"),
            "system_content_kwargs": _json_flag(system_content, param_hint="--system-content"),
            "user_content_kwargs": _json_flag(user_content, param_hint="--user-content"),
        }
    )
    input_fields = compact(
        {
            "text": text,
            "attachments": given_attachments or None,
            "unseen": _json_flag(unseen, param_hint="--unseen"),
        }
    )
    body = _request_body(input_file, fields, input_fields)
    end: tuple[str, Any] | None = None
    lines = SessionEventLines(line_start=event_line_start, message_ends=_MESSAGE_ENDS)
    readable = stream and not ctx_obj.json_output
    with ctx_obj.client() as client:
        if given_attachments:
            body["input"]["attachments"] = _attachments(client, given_attachments, files)
        try:
            for event, data, frame_id in client.stream("POST", "/api/model-call", json=body):
                if readable:
                    _print_readable(lines, event, json.loads(data))
                elif stream:
                    print_frame(event, data, frame_id)
                if event in _ENDS:
                    end = (event, json.loads(data))
        finally:
            write_text(lines.end_open_line(), nl=False)
    if end is None:
        raise click.ClickException("the model call's stream ended without its result")
    event, payload = end
    if event == "error":
        raise click.ClickException(payload["message"])
    if not stream:
        _print_result(payload, json_output=ctx_obj.json_output)
