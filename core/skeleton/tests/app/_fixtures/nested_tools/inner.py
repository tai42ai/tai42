"""A tools submodule: importing it registers ``nested_greet`` against the bound app."""

from tai42_contract.app import tai42_app


@tai42_app.tools.tool
def nested_greet(name: str) -> str:
    """Greet someone by name."""
    return f"hello {name}"
