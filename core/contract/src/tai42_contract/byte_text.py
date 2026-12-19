"""A count of bytes as a message names it."""


def byte_count_text(count: int) -> str:
    """``count`` with its unit, singular for one: ``1 byte``, ``0 bytes``, ``2 bytes``."""
    return f"{count} byte{'' if count == 1 else 's'}"


__all__ = ["byte_count_text"]
