"""Fixture tools under names a branch's name must keep apart or cannot be a Python identifier:
a hyphenated name, the same name underscored, and one leading with a digit."""

from tai42_contract.app import tai42_app


@tai42_app.tools.tool(name="my-tool")
def my_tool(text: str) -> str:
    """Echo the text."""
    return text


@tai42_app.tools.tool(name="my_tool")
def my_underscored_tool(text: str) -> str:
    """Echo the text, marked."""
    return f"underscored {text}"


@tai42_app.tools.tool(name="2fa")
def two_fa(text: str) -> str:
    """Echo the text."""
    return text
