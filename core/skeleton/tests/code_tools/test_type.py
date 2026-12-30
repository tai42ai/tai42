"""The type of a code tool in Python: its declaration, and what a record of it is refused for or read as."""

from __future__ import annotations

import pytest
from tai42_contract.connectors.types import ConnectorTypeFacts, lines_for_owner

from tai42_skeleton.code_tools.type import CODE_PYTHON
from tai42_skeleton.connectors.custom.validation import validated_declaration

from ._records import code_record

_EXAMPLE = '''def word_count(text: str) -> dict[str, int]:
    """Count the words of a text.

    Args:
        text: The text to count.
    """
    return {"words": len(text.split())}
'''


def test_the_declaration_is_whole():
    declared = {name: getattr(CODE_PYTHON, name) for name in ConnectorTypeFacts.model_fields}
    assert ConnectorTypeFacts(**declared) == ConnectorTypeFacts.model_validate(
        {
            "id": "code-python",
            "label": "Code tool (Python)",
            "description": "Python functions you write here. The platform runs them in your sandbox with your own "
            "accounts and serves them to agents as tools.",
            "launch": "sandbox",
            "session": "owner",
            "runs_as": "optional",
            "listing": "write",
            "lines": {
                "about": "Runs in <owner display name>'s sandbox, whoever calls it, beside everything else they run "
                "under its sandbox profile; files it writes stay there. Its calls into the platform run as their key; "
                "what those answer is part of each caller's run.",
                "connect": "This tool is <owner display name>'s code. It runs in their sandbox with their own "
                "accounts and, where it calls the platform, as their key; you give it nothing but each call's "
                "arguments, and your run shows what those calls answered.",
            },
            "definition": (
                {
                    "field": "code",
                    "label": "Code",
                    "kind": "code",
                    "language": "python",
                    "required": True,
                    "help": "Every top-level function whose name does not start with _ becomes a tool: its type hints "
                    "are the input, its docstring the description, its return hint the result. Tools are served as "
                    "<connector name>__<function>.",
                    "example": _EXAMPLE,
                    "starts": True,
                },
                {
                    "field": "packages",
                    "label": "Packages",
                    "kind": "lines",
                    "required": False,
                    "help": "One per line, pinned: httpx==0.28.1. Saving fixes every version they need; your sandbox "
                    "fetches them at the first start.",
                    "starts": True,
                },
                {
                    "field": "connections",
                    "label": "Connections",
                    "kind": "connectors",
                    "required": False,
                    "help": "Your own account at each is given to your code on every call, whoever calls; nobody "
                    'else\'s ever is. Read it as connections["<connector id>"].',
                    "starts": True,
                },
                {
                    "field": "variables",
                    "label": "Variables",
                    "kind": "variables",
                    "required": False,
                    "help": "Variables you may use, given to your code on every call, whoever calls; a caller's never "
                    'are. Read one as variables["<name>"].',
                },
            ),
            "credential": {"kinds": ("none",)},
        }
    )


@pytest.mark.usefixtures("small_runner")
def test_a_record_is_read_as_one_server_connected_with_nothing():
    descriptor = validated_declaration(code_record())
    (way,) = descriptor.ways
    assert (way.id, way.credential.kind) == ("connect", "none")
    assert {key: sub.display_name for key, sub in descriptor.sub_services.items()} == {"default": "Shouts"}
    connect = lines_for_owner(descriptor.lines, "Alice").connect
    assert connect is not None
    assert connect.startswith("This tool is Alice's code.")


def test_no_credential_is_the_one_kind():
    form = {"kind": "form", "fields": [{"name": "KEY", "label": "Key"}]}
    with pytest.raises(ValueError, match="credential") as caught:
        validated_declaration(code_record(credential=form))
    assert str(caught.value) == "connector shouts: credential kind form is not one of code-python's kinds: none"
