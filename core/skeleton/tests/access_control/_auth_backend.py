"""The access-control auth backend driven as the decision middleware drives it: a verifier over a fixed table of
tokens, the request it reads, and its two steps run in order."""

from __future__ import annotations

from fastmcp.server.auth import AccessToken
from starlette.authentication import AuthCredentials, BaseUser
from starlette.requests import Request

from tai42_skeleton.access_control.backend import AccessControlAuthBackend
from tai42_skeleton.access_control.settings import AccessControlSettings


class TokenTableVerifier:
    """Verifies a fixed set of valid tokens; optionally raises for one token."""

    def __init__(self, valid: dict[str, str], raise_for: set[str] | None = None) -> None:
        self._valid = valid
        self._raise_for = raise_for or set()

    async def verify_token(self, token: str) -> AccessToken | None:
        if token in self._raise_for:
            raise RuntimeError("verifier blew up")
        user_id = self._valid.get(token)
        if not user_id:
            return None
        return AccessToken(token=token, client_id=user_id, scopes=[], claims={"sub": user_id})


def http_connection(
    headers: dict[str, str] | None = None, path="/x", method: str | None = "GET", root_path=""
) -> Request:
    """A request carrying ``headers`` to ``path``, as the auth backend reads it."""
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    # ``path`` is the full ASGI target as the server receives it — under a mount prefix
    # it still carries that prefix, with ``root_path`` naming the prefix (exactly what
    # uvicorn and the test client set). ``raw_path`` mirrors ``path`` as the server sends it.
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "raw_path": path.encode("ascii"),
            "root_path": root_path,
            "query_string": b"",
            "headers": raw,
        }
    )


def auth_backend(verifier, settings=None) -> AccessControlAuthBackend:
    """The auth backend over ``verifier``, the default access-control settings unless ``settings`` is given."""
    return AccessControlAuthBackend(verifier, settings or AccessControlSettings())


async def authenticate_and_decide(backend: AccessControlAuthBackend, conn: Request) -> tuple[AuthCredentials, BaseUser]:
    """The backend's two steps, the credential then the policy, as the decision middleware runs them.

    The identity bind between them is the middleware's (its own tests); the renderer here is a fake.
    """
    caller = await backend.authenticate(conn)
    assert caller is not None
    await backend.decide_policy(conn, caller)
    return caller.credentials, caller.user
