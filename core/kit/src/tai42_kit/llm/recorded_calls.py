"""A model's tool calls as a record holds them: the arguments each tool's input schema marks a secret wrapped.

One call stands in a message several times: in its ``tool_calls``, in the provider's own content block and in
its ``additional_kwargs``. Each is a mapping that names the tool beside the arguments, as an object or as JSON text.
A broken call's ``error`` is the provider adapter's own text, which may quote the arguments anywhere: where the tool
marks a secret it is the placeholder whole.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final

from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool
from tai42_contract.secrets import SECRET_PLACEHOLDER

from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema
from tai42_kit.utils.data.recorded_arguments import recorded_arguments, recorded_arguments_text

__all__ = ["RecordedToolCalls"]

# The keys a tool call's arguments stand under: the library's, the providers' and, in a streamed block, the text
# the arguments came as.
_ARGUMENTS_KEYS: Final = ("args", "arguments", "input", "partial_json")


class RecordedToolCalls:
    """The calls of one run's ``tools`` as its records hold them. A call of any other tool is recorded as given.

    What is given is never mutated, and is itself the answer where it holds no call of a tool that marks a secret.
    """

    def __init__(self, tools: Iterable[BaseTool] = ()) -> None:
        """Bind the run's tools; the schema of each is read at its first call."""
        self._tools = {tool.name: tool for tool in tools}
        self._marking: dict[str, ArgumentSchema | None] = {}

    def arguments(self, tool: str, arguments: Any) -> Any:
        """The ``arguments`` of a call of ``tool``, an object or its JSON text, as a record holds them."""
        schema = self._marking_schema(tool)
        if schema is None:
            return arguments
        if isinstance(arguments, str):
            return recorded_arguments_text(arguments, schema)
        return recorded_arguments(arguments, schema)

    def is_marked_call(self, value: Any) -> bool:
        """Whether ``value`` is itself a call of a tool whose schema marks a secret."""
        return self._is_call(value) and self._marking_schema(value["name"]) is not None

    def within(self, value: Any) -> Any:
        """``value`` with every call in its lists, objects and model answers, at any depth, as a record holds it."""
        return self._within(value) if self._tools else value

    def _is_call(self, value: Any) -> bool:
        if not isinstance(value, dict):
            return False
        name = value.get("name")
        return isinstance(name, str) and name in self._tools and any(key in value for key in _ARGUMENTS_KEYS)

    def _within(self, value: Any) -> Any:
        if value is None or isinstance(value, (str, int, float)):
            return value
        if isinstance(value, dict):
            if self._is_call(value):
                return self._call(value)
            changed = self._changed(value.items())
            return {**value, **changed} if changed else value
        if isinstance(value, (list, tuple)):
            changed = self._changed(enumerate(value))
            return [changed.get(index, member) for index, member in enumerate(value)] if changed else value
        if isinstance(value, AIMessage):
            changed = self._changed(value)
            return value.model_copy(update=changed) if changed else value
        return value

    def _call(self, call: dict[str, Any]) -> dict[str, Any]:
        if self._marking_schema(call["name"]) is None:
            return call
        recorded = {k: self.arguments(call["name"], v) if k in _ARGUMENTS_KEYS else v for k, v in call.items()}
        if recorded.get("error") is not None:
            recorded["error"] = SECRET_PLACEHOLDER
        return recorded

    def _changed(self, members: Iterable[tuple[Any, Any]]) -> dict[Any, Any]:
        """The ``members`` a record holds in another form than given, in that form."""
        changed: dict[Any, Any] = {}
        for key, member in members:
            recorded = self._within(member)
            if recorded is not member:
                changed[key] = recorded
        return changed

    def _marking_schema(self, name: str) -> ArgumentSchema | None:
        """What the tool ``name`` says of its arguments; ``None`` where it marks none, or is no tool of the run."""
        if name not in self._tools:
            return None
        if name not in self._marking:
            tool = self._tools[name]
            held = tool.args_schema
            schema = ArgumentSchema(held if isinstance(held, dict) else tool.get_input_jsonschema())
            self._marking[name] = schema if schema.marks_a_secret(schema.arguments()) else None
        return self._marking[name]
