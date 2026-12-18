"""The refusal text of a ``template_jq`` program the jq compile check refuses."""

from __future__ import annotations

from tai42_kit.states.template_jq import TemplateJqCompileError


def template_jq_refusal(exc: TemplateJqCompileError) -> str:
    """The refusal of a ``template_jq`` program the jq compile check refuses: its name, then the refusal's message."""
    return f"template_jq {exc.program!r} is refused: {exc}"
