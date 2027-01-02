"""The program the worker compiles a source to, outside its cache."""

from typing import Any

from tai42_kit.utils.data.jq_worker import JqSource, _bounded_text, _compile_bounded


def compiled(source: JqSource) -> Any:
    """The compiled bounded program of ``source``, or the refusal its compile raises."""
    return _compile_bounded(source, _bounded_text(source))
