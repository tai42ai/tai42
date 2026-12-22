"""A write of the stored env checked against the settings agent kinds declare, each by its reader."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from tai42_kit.settings import present_env_value

#: A kind's setting under the check and the reader of its value, which raises ``ValueError`` naming the
#: setting on a value it refuses.
CheckedSetting = tuple[str, Callable[[str], object]]


def refuse_kind_setting_writes(
    changes: Mapping[str, str], stored: Mapping[str, str], checked: Iterable[CheckedSetting]
) -> None:
    """Refuse a write setting a checked setting to a value its reader refuses.

    Change-aware: a value the write sets as the stored env holds it is not read again. Raises
    ``ValueError`` naming every refused setting, one per line, before anything is written.
    """
    refusals: list[str] = []
    for setting, read in checked:
        value = present_env_value(changes, setting)
        if value is None or value == present_env_value(stored, setting):
            continue
        try:
            read(value)
        except ValueError as exc:
            refusals.append(str(exc))
    if refusals:
        raise ValueError("\n".join(refusals))


__all__ = ["CheckedSetting", "refuse_kind_setting_writes"]
