"""Fixture storage module: importing it registers its own provider class."""

from tai42_contract.app import tai42_app

from ..._fakes.memory_storage import InMemoryBytesStorage


@tai42_app.storage.register_storage
class SecondStorage(InMemoryBytesStorage):
    """The storage the second configuration names."""
