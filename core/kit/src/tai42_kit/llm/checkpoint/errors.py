"""The errors a checkpoint store raises for a value it cannot hold or read back, and for a delete it cannot finish."""


class CheckpointSerializationError(Exception):
    """A checkpoint value could not be stored faithfully, or a stored value could not be read back.

    The guard converts ormsgpack's ``MsgpackEncodeError`` into this typed error so a value
    the serializer cannot encode fails loudly — never a silent pickle fallback, never an
    opaque engine crash. The checkpoint guard owns the storage integer range: an integer
    outside the native msgpack range ``[-2**63, 2**64-1]`` has no encoding, and the message
    NAMES the offending path. A store's codec raises it for a value it cannot store
    faithfully and for a stored value it cannot decode.
    """


class CheckpointDeleteError(Exception):
    """A checkpoint thread still holds what a delete was to remove: the store could not take it out whole."""
