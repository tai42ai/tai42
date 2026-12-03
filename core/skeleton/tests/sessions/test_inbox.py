"""A turn's attachments written into its inbox: one file per attachment, whatever names they carry."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionInput

from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.sessions.actor import inbox

_MEDIA = {
    media_id: ServedMediaRecord(mime=mime, data=data, kind=MediaKind.IMAGE, filename=filename, expires_in=60)
    for media_id, mime, data, filename in (
        ("m1", "image/jpeg", b"first", "image.jpg"),
        ("m2", "image/jpeg", b"second", "image.jpg"),
        ("m3", "image/png", b"third", None),
    )
}


class _Sandbox:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def put_file(self, path: str, data: bytes) -> None:
        self.files[path] = data


@pytest.fixture(autouse=True)
def _stored_media(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        return _MEDIA[media_id]

    monkeypatch.setattr(inbox, "load_served_media", load)


async def test_two_attachments_of_one_name_are_two_files_each_with_its_own_bytes() -> None:
    sandbox = _Sandbox()
    held = SimpleNamespace(session_id="s1", sandbox=sandbox)
    resolved = await inbox.resolve_attachments(held, 3, SessionInput(text="look", attachments=["m1", "m2", "m3"]))  # type: ignore[arg-type]
    paths = [attachment.path for attachment in resolved.attachments]
    assert paths == [".inbox/3/image.jpg", ".inbox/3/image-2.jpg", ".inbox/3/m3"]
    assert [sandbox.files[path] for path in paths] == [b"first", b"second", b"third"]
    assert [attachment.media_type for attachment in resolved.attachments] == ["image/jpeg", "image/jpeg", "image/png"]
