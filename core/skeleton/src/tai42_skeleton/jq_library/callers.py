"""Who calls the defs of an uploaded jq library file, and those of a state template's jq file.

The callers of a def are the files and templates of another owner whose copies call it, read from the library held.
A program that calls a def holds none: its call is read as it composes.
"""

from __future__ import annotations

from tai42_contract.tools import ReferenceHolder
from tai42_kit.utils.data.jq_util import library_callers

from tai42_skeleton.app import instance
from tai42_skeleton.jq_library.places import template_file_id, template_name, uploaded_file_id, uploaded_file_key
from tai42_skeleton.tools import holder_kinds

__all__ = ["library_file_callers", "template_file_callers"]


async def library_file_callers(keys: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """The callers of the defs of each uploaded file of ``keys``."""
    return await _callers({uploaded_file_id(key): key for key in keys})


async def template_file_callers(templates: frozenset[str]) -> dict[str, list[ReferenceHolder]]:
    """The callers of the defs of the jq file of each state template of ``templates``."""
    return await _callers({template_file_id(name): name for name in templates})


async def _callers(names: dict[str, str]) -> dict[str, list[ReferenceHolder]]:
    """The callers of the defs of each file of ``names``, a file id to the name its record bears, by that name."""
    library = await instance.app._jq_library.current()
    called = names.keys() & set(library.files)
    if not called:
        return {}
    owners = {one.source: one.owner for one in library.defs}
    held: dict[str, list[ReferenceHolder]] = {}
    for file_id, calls in (await library_callers(library, called)).items():
        if holders := [_holder(caller, call) for caller, call in calls if owners[caller] != owners[file_id]]:
            held[names[file_id]] = holders
    return held


def _holder(file_id: str, call: str) -> ReferenceHolder:
    """The file or the template whose copy ``file_id`` calls the def ``call``."""
    if (key := uploaded_file_key(file_id)) is not None:
        kind, name = holder_kinds.JQ_LIBRARY_FILE, key
    elif (template := template_name(file_id)) is not None:
        kind, name = holder_kinds.STATE_TEMPLATE, template
    else:
        raise ValueError(f"{file_id!r} is no file of the jq library")
    return kind.holder(name=name, summary=f"{kind.kind} {name!r} calls {call!r}")
