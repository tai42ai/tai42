"""Every change of a file of the jq library goes through the library's own writes.

They hold the library's lock and check the whole library with the change in it. The door of the stored files refuses a
key under the library's place, so a write that passes there never names one.
"""

from __future__ import annotations

from pathlib import Path

from _whole_repo_checks.doors import DoorBehaviour, door_report
from _whole_repo_checks.guarded_paths import unguarded_doors
from _whole_repo_checks.instances import Instances, shipped_classes
from _whole_repo_checks.source_calls import product_calls, product_modules

ROOT = Path(__file__).resolve().parents[2]

_STORE_CLASSES = ("ResourceManager", "Storage")
_WRITES = {
    "delete",
    "delete_object",
    "delete_objects",
    "delete_template",
    "delete_template_dir",
    "upload",
    "upload_bytes",
    "upload_template",
}
_LIBRARY_WRITES = "tai42_skeleton.jq_library.writes."
_STORE = "tai42_skeleton.template.store_writes."
_REFUSES_THE_LIBRARY = "tai42_skeleton.storage.stored_files._refuse_platform_place"


def test_every_store_write_goes_through_the_library_or_refuses_its_place() -> None:
    modules = product_modules(ROOT)
    stores = Instances(modules, shipped_classes(modules, *_STORE_CLASSES))
    writes = [call for call in product_calls(ROOT) if stores.called_on(call, _WRITES)]
    assert any(write.door.startswith(_LIBRARY_WRITES) for write in writes)
    # The store's own methods write what each of their callers names.
    doors = [write for write in writes if not write.door.startswith((_LIBRARY_WRITES, _STORE))]
    open_doors = unguarded_doors(ROOT, {door.door for door in doors}, {_REFUSES_THE_LIBRARY})
    unguarded = [
        DoorBehaviour.JQ_LIBRARY_WRITES.unguarded(
            door.door, door.place, "writes to the store with no refusal of the jq library's place"
        )
        for door in doors
        if door.door in open_doors
    ]
    report = door_report(ROOT, DoorBehaviour.JQ_LIBRARY_WRITES, unguarded)
    assert not report, report
