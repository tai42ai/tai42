"""A file uploaded through the media door: the upload's body and headers, and the upload's media id."""

from __future__ import annotations

from tai42_e2e.httpapi import ApiClient


def media_upload(name: str, mime: str, data: bytes) -> tuple[bytes, dict[str, str]]:
    """A ``POST /api/media`` body of one file and its headers."""
    boundary = "e2e-media-boundary"
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


async def uploaded_media(api: ApiClient, name: str, mime: str, data: bytes) -> str:
    """Upload ``data`` as the caller's file ``name`` through the media door; its media id."""
    body, headers = media_upload(name, mime, data)
    uploaded = await api.request_raw("POST", "/api/media", content=body, headers=headers)
    assert uploaded.status_code == 200, uploaded.text
    return str(uploaded.json()["data"]["media_id"])


__all__ = [
    "media_upload",
    "uploaded_media",
]
