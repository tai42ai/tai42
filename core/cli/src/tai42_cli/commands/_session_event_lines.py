"""A stream of session-vocabulary events as the lines a person reads in a terminal.

Each event is one line, its start given by the caller (a session's ``<at> #<turn> <event>``, a bare ``<event>``) then
its summary, with what does not fit a line under it. A delta's line stays open and grows with the deltas of its
message until another event ends it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, Final, NamedTuple

from tai42_cli.render import strip_control

_DELTAS: Final = frozenset({"message.delta", "reasoning.delta"})
_SESSION_ENDS: Final = frozenset({"session.failed", "session.closed", "session.expired"})

#: The events that end a session's message, dropping its printed deltas.
SESSION_MESSAGE_ENDS: Final = frozenset({"message.final", "turn.ended"})


class _MessageKey(NamedTuple):
    """What the events of one message share: their turn and, for open work's, the work."""

    turn: int | None
    work_id: str | None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _text(value: Any) -> str:
    """A value as printed: a string as it is, its line breaks and tabs kept, null empty, any other value as JSON.

    Stripped here so that a line's spacing and cut are decided on what the terminal shows.
    """
    if value is None:
        return ""
    return strip_control(value if isinstance(value, str) else _json(value))


def _pairs(data: Mapping[str, Any]) -> str:
    return " ".join(f"{_text(name)}={_text(value)}" for name, value in data.items())


def _pairs_present(data: Mapping[str, Any], *names: str) -> list[str]:
    return [f"{name}={_text(data[name])}" for name in names if data.get(name) is not None]


def _result_line(result: Any, columns: int) -> str:
    line = strip_control(_json(result))
    return line if len(line) <= columns else line[: columns - 1] + "…"


def _input(data: Mapping[str, Any], _columns: int) -> str:
    parts = [f"[{_text(data['door'])}]"]
    if data["text"]:
        parts.append(_text(data["text"]))
    if data["attachments"]:
        parts.append(f"+{len(data['attachments'])} attachments")
    if "cause" in data:
        parts.append(f"dropped: {_text(data['cause'])}")
    return " ".join(parts)


def _turn_started(data: Mapping[str, Any], _columns: int) -> str:
    if "input_id" in data:
        return f"input={_text(data['input_id'])}"
    return f"origin={_text(data['origin'])}"


def _turn_ended(data: Mapping[str, Any], _columns: int) -> str:
    parts = [f"duration={_text(data['duration_ms'])}ms"]
    if data["stopped"]:
        parts.append("stopped")
    return " ".join([*parts, *_pairs_present(data, "cause", "origin")])


def _call(data: Mapping[str, Any], _columns: int) -> str:
    arguments = _text(data["arguments"]) if "arguments" in data else "(arguments not stored)"
    return f"{_text(data['name'])} {arguments}"


def _call_result(data: Mapping[str, Any], columns: int) -> str:
    name = _text(data["name"])
    if not data["ok"]:
        return f"{name} error: {_text(data['error'])}"
    result = _result_line(data["result"], columns) if "result" in data else "(result not stored)"
    return f"{name} ok\n{result}"


def _ask(data: Mapping[str, Any], _columns: int) -> str:
    ask_id, answer_format = _text(data["ask_id"]), data["answer_format"]
    if answer_format == "external":
        door = "continue at the link above"
    else:
        reply = "--text <reply>" if answer_format == "free" else "--answer <json>"
        door = f"answer with: tai interactions answer {ask_id} {reply}"
    return "\n".join(
        [
            f"{ask_id} {_text(answer_format)}: {_text(data['question'])}",
            *_pairs_present(data, "options", "schema", "url", "payload"),
            door,
        ]
    )


def _work_finished(data: Mapping[str, Any], columns: int) -> str:
    summary = " ".join([_text(data["work_id"]), *_pairs_present(data, "ok", "result_path")])
    return f"{summary}\n{_result_line(data['result'], columns)}"


def _usage(data: Mapping[str, Any], _columns: int) -> str:
    return _pairs({"in": data["input_tokens"], "out": data["output_tokens"], "cost": data["cost_usd"]})


def _tools_changed(data: Mapping[str, Any], _columns: int) -> str:
    return " ".join([*(f"+{_text(name)}" for name in data["added"]), *(f"-{_text(name)}" for name in data["removed"])])


#: Each event's summary over its data and the terminal's width; an event of no name here prints its data as JSON.
_SUMMARIES: Final[Mapping[str, Callable[[Mapping[str, Any], int], str]]] = {
    "kind.shutdown_failed": lambda data, _: _pairs(data),
    "input.received": _input,
    "input.queued": _input,
    "input.dropped": _input,
    "turn.started": _turn_started,
    "turn.ended": _turn_ended,
    "tool.call": _call,
    "tool.result": _call_result,
    "bridge.call": _call,
    "bridge.result": _call_result,
    "ask": _ask,
    "ask.answered": lambda data, _: f"{_text(data['ask_id'])} by={_text(data['by'])}",
    "ask.expired": lambda data, _: _text(data["ask_id"]),
    "ask.withdrawn": lambda data, _: f"{_text(data['ask_id'])} cause={_text(data['cause'])}",
    "background.started": lambda data, _: f"{_text(data['work_id'])} {_text(data['label'])}",
    "background.finished": _work_finished,
    "background.lost": lambda data, _: f"{_text(data['work_id'])} lost: {_text(data['cause'])}",
    "usage": _usage,
    "tools.changed": _tools_changed,
    "error": lambda data, _: f"{_text(data['code'])}: {_text(data['message'])}",
}


def _summary(event: str, data: Mapping[str, Any], columns: int) -> str:
    if event.startswith("session."):
        return _pairs(data)
    summarise = _SUMMARIES.get(event)
    return _text(data) if summarise is None else summarise(data, columns)


def session_line_start(frame: Mapping[str, Any]) -> str:
    """A session event's line start: ``<at> #<turn> <event>``."""
    return f"{_text(frame['at'])} #{_text(frame['turn'])} {_text(frame['event'])}"


def event_line_start(frame: Mapping[str, Any]) -> str:
    """The line start of an event that carries no time and no turn: its name alone."""
    return _text(frame["event"])


class SessionEventLines:
    """The lines of one stream's events, in the order it receives them."""

    def __init__(
        self,
        *,
        line_start: Callable[[Mapping[str, Any]], str],
        message_ends: frozenset[str] = SESSION_MESSAGE_ENDS,
    ) -> None:
        """Start with no line open and no delta printed.

        ``line_start`` is each line's start from its frame; ``message_ends`` names the events that end a message.
        """
        self._line_start = line_start
        self._message_ends = message_ends
        self._open_line: tuple[str, _MessageKey] | None = None
        self._printed_deltas: dict[_MessageKey, list[str]] = {}

    def print_of(self, frame: Mapping[str, Any], *, columns: int) -> str:
        """What ``frame`` adds to a terminal ``columns`` wide, the end of the line it ends included."""
        event, data = frame["event"], frame["data"]
        key = _MessageKey(frame.get("turn"), frame.get("work_id"))
        if event in _DELTAS:
            return self._delta(frame, key)
        summary = self._final(data, key) if event == "message.final" else _summary(event, data, columns)
        self._end_messages(event, data, key)
        space = " " if summary and not summary.startswith("\n") else ""
        return f"{self.end_open_line()}{self._line_start(frame)}{space}{summary}\n"

    def end_open_line(self) -> str:
        """The line break that ends the open delta line, empty where none is open."""
        if self._open_line is None:
            return ""
        self._open_line = None
        return "\n"

    def _delta(self, frame: Mapping[str, Any], key: _MessageKey) -> str:
        event, text = frame["event"], frame["data"]["text"]
        if event == "message.delta":
            self._printed_deltas.setdefault(key, []).append(text)
        if self._open_line == (event, key):
            return _text(text)
        ended = self.end_open_line()
        self._open_line = (event, key)
        return f"{ended}{self._line_start(frame)} {_text(text)}"

    def _final(self, data: Mapping[str, Any], key: _MessageKey) -> str:
        """The final's text, unless its message's printed deltas are the whole of it, then its structured value."""
        printed = "".join(self._printed_deltas.get(key, []))
        text = "" if printed == data["text"] else _text(data["text"])
        return "\n".join([text, *_pairs_present(data, "structured")])

    def _end_messages(self, event: str, data: Mapping[str, Any], key: _MessageKey) -> None:
        """Drop the printed deltas of every message ``event`` ends."""
        if event in _SESSION_ENDS:
            self._printed_deltas.clear()
        elif event in self._message_ends:
            self._printed_deltas.pop(key, None)
        elif event in {"background.finished", "background.lost"}:
            self._printed_deltas.pop(_MessageKey(key.turn, data["work_id"]), None)


__all__ = ["SESSION_MESSAGE_ENDS", "SessionEventLines", "event_line_start", "session_line_start"]
