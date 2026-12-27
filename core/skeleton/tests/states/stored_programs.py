"""The rendered program texts of template rows a test stores or archives directly."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def stored_programs(row: Mapping[str, Any]) -> dict[str, str]:
    """The row's ``programs``; for a row stored without them, the inline text of each of its programs."""
    if "programs" in row:
        return dict(row["programs"])
    return _inline_texts(row["body"])


def archived_programs(documents: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str]]:
    """A backup's ``template_programs`` for ``documents``, each inline program's text by its template and name."""
    return {document["name"]: texts for document in documents if (texts := _inline_texts(document))}


def _inline_texts(document: Mapping[str, Any]) -> dict[str, str]:
    programs = document.get("template_jq") or {}
    return {name: program["jq"]["content"] for name, program in programs.items() if "content" in program["jq"]}
