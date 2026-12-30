"""The custom connector type of a code tool in Python."""

from __future__ import annotations

from typing import Final

from tai42_contract.connectors.providers import ConnectorDescriptor, ConnectorLines
from tai42_contract.connectors.types import (
    OWNER_DISPLAY_NAME,
    ConnectorType,
    CredentialRule,
    CustomConnectorRecord,
    DefinitionField,
)

from tai42_skeleton.code_tools.compile import code_launch
from tai42_skeleton.connectors.custom.descriptor import custom_descriptor

_LINES: Final = ConnectorLines(
    about=(
        f"Runs in {OWNER_DISPLAY_NAME}'s sandbox, whoever calls it, beside everything else they run under its "
        "sandbox profile; files it writes stay there. Its calls into the platform run as their key; what those "
        "answer is part of each caller's run."
    ),
    connect=(
        f"This tool is {OWNER_DISPLAY_NAME}'s code. It runs in their sandbox with their own accounts and, where it "
        "calls the platform, as their key; you give it nothing but each call's arguments, and your run shows what "
        "those calls answered."
    ),
)

_EXAMPLE: Final = '''def word_count(text: str) -> dict[str, int]:
    """Count the words of a text.

    Args:
        text: The text to count.
    """
    return {"words": len(text.split())}
'''


def _compile(record: CustomConnectorRecord) -> ConnectorDescriptor:
    return custom_descriptor(record, code_launch(record), _LINES)


CODE_PYTHON: Final = ConnectorType(
    id="code-python",
    label="Code tool (Python)",
    description=(
        "Python functions you write here. The platform runs them in your sandbox with your own accounts and serves "
        "them to agents as tools."
    ),
    launch="sandbox",
    session="owner",
    runs_as="optional",
    lines=_LINES,
    listing="write",
    definition=(
        DefinitionField(
            field="code",
            label="Code",
            kind="code",
            language="python",
            required=True,
            help=(
                "Every top-level function whose name does not start with _ becomes a tool: its type hints are the "
                "input, its docstring the description, its return hint the result. Tools are served as "
                "<connector name>__<function>."
            ),
            example=_EXAMPLE,
            starts=True,
        ),
        DefinitionField(
            field="packages",
            label="Packages",
            kind="lines",
            required=False,
            help=(
                "One per line, pinned: httpx==0.28.1. Saving fixes every version they need; your sandbox fetches "
                "them at the first start."
            ),
            starts=True,
        ),
        DefinitionField(
            field="connections",
            label="Connections",
            kind="connectors",
            required=False,
            help=(
                "Your own account at each is given to your code on every call, whoever calls; nobody else's ever is. "
                'Read it as connections["<connector id>"].'
            ),
            starts=True,
        ),
        DefinitionField(
            field="variables",
            label="Variables",
            kind="variables",
            required=False,
            help=(
                "Variables you may use, given to your code on every call, whoever calls; a caller's never are. Read "
                'one as variables["<name>"].'
            ),
        ),
    ),
    credential=CredentialRule(kinds=("none",)),
    compile=_compile,
)
