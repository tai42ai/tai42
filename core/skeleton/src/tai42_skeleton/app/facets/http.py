"""The ``app.http`` facade (middleware/custom_route/mount-base)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import _Facet

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from typing import Any

    from pydantic import BaseModel
    from starlette.requests import Request
    from starlette.responses import Response
    from tai42_contract.app import DeclaredRouteMetadata, HostedUiPaths

    from tai42_skeleton.app.route_registry.route_action import RouteAction


class HttpFacet(_Facet):
    """``app.http`` — middleware + custom-route registration (``AppHttp``)."""

    def middleware(self, cls: type | None = None, **options: Any) -> Callable[..., Any]:
        """Register an ASGI middleware class (usable bare or with options)."""
        return self._app._http_surface.middleware(cls, **options)

    def mount_base(self) -> str:
        """Return the URL prefix custom routes and mounts are served under."""
        return self._app._http_surface.mount_base()

    def public_base_url(self) -> str | None:
        """Return the deployment's public address (``TAI_PUBLIC_BASE_URL``); ``None`` while unset."""
        return self._app._http_surface.public_base_url()

    def hosted_ui(self) -> HostedUiPaths:
        """Return the page addresses of the hosted UI, as the deployment declares them."""
        return self._app._http_surface.hosted_ui()

    def custom_route(
        self,
        path: str,
        methods: list[str],
        name: str | None = None,
        include_in_schema: bool = True,
        *,
        door: str,
        summary: str,
        tags: list[str],
        response_model: type[BaseModel] | None,
        request_model: type[BaseModel] | None = None,
        query_model: type[BaseModel] | None = None,
        authed: bool | None = None,
        destructive: bool = False,
        action: RouteAction | None = None,
        self_service: bool = False,
        any_authenticated: bool = False,
        pre_auth: bool = False,
        declared: DeclaredRouteMetadata | None = None,
        no_body_reason: str | None = None,
        enveloped: bool = True,
        success_media_types: Mapping[str, tuple[str, ...]] | None = None,
    ) -> Callable[[Callable[[Request], Awaitable[Response]]], Callable[[Request], Awaitable[Response]]]:
        """Register a custom HTTP route with its schema, auth, and OpenAPI metadata."""
        return self._app._http_surface.custom_route(
            path,
            methods,
            name,
            include_in_schema,
            door=door,
            summary=summary,
            tags=tags,
            response_model=response_model,
            request_model=request_model,
            query_model=query_model,
            authed=authed,
            destructive=destructive,
            action=action,
            self_service=self_service,
            any_authenticated=any_authenticated,
            pre_auth=pre_auth,
            declared=declared,
            no_body_reason=no_body_reason,
            enveloped=enveloped,
            success_media_types=success_media_types,
        )

    def use_raw_path_key(self, path_prefix: str) -> None:
        """Serve routes under ``path_prefix`` from the raw, undecoded request path."""
        return self._app._http_surface.use_raw_path_key(path_prefix)
