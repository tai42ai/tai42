"""The refusal text of a ``template_jq`` program that does not compile."""

from __future__ import annotations

from tai42_kit.states.template_jq import TemplateJqCompileError


def template_jq_refusal(exc: TemplateJqCompileError) -> str:
    """The refusal of a ``template_jq`` program that does not compile: its name, then jq's message."""
    return f"template_jq {exc.program!r} is not a valid jq expression: {exc}"
