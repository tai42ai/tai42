"""The HTTP route-registration surface: the route action, its declared metadata, and ``AppHttp``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.responses import Response

#: A route's authorization character — the single class deciding how a route is
#: reached. ``read`` / ``write`` are grantable through a role's per-tag level;
#: ``fenced`` is the admin-only mutation fence and ``secret`` the admin-only
#: bulk-secret read fence, neither opened by any per-tag level. Passed to
#: :meth:`AppHttp.custom_route` as ``action``, which every authed route declares.
RouteAction = Literal["read", "write", "fenced", "secret"]


@dataclass(frozen=True)
class RateLimitBudget:
    """A route family's default flood-control budget: requests per 60 s window and per 10 s burst window."""

    limit: int
    burst: int


@dataclass(frozen=True)
class DeclaredRouteMetadata:
    """The behavioral OpenAPI properties a route DECLARES.

    A route registered through the operations adapter supplies this
    from its operation's metadata + declared error classes; a native ``/api/*``
    handler passes it explicitly at its ``custom_route`` registration. Its
    ``reload_gated`` / ``reads_body`` / error statuses / success status feed the
    emitted spec and the coverage/parity gates.

    ``additional_success_statuses`` names further 2xx codes one method may answer
    besides ``success_status``; each is emitted as its own success response.

    ``error_models`` names the body of each refusal the route answers with a model of its own in
    place of the plain ``{"error": …}`` envelope, by status; such a status is not among
    ``error_statuses``. The body is wrapped as the route's success body is.
    """

    reload_gated: bool
    reads_body: bool
    error_statuses: tuple[int, ...]
    success_status: int
    additional_success_statuses: tuple[int, ...] = ()
    error_models: Mapping[int, type[BaseModel]] = field(default_factory=dict[int, type[BaseModel]])
    #: A per-route override of the app-wide request body cap
    #: (``TAI_BODY_LIMIT_MAX_BODY_BYTES``): the app's request-body limit honours THIS bound for the
    #: matched route (both its up-front Content-Length reject and its running-total guard) instead of
    #: the global default. ``None`` = the global default applies. A door that streams a large payload
    #: under its own bound (a media upload capped per-kind by the ingestion seam) declares it here.
    max_body_bytes: int | None = None
    #: The route's own body bound resolved per request, in place of a fixed ``max_body_bytes``: awaited
    #: before any of the body is read, with the request's path parameters as the route's template names
    #: them, each its percent-decoded text. The bound it answers is honoured as ``max_body_bytes`` is.
    #: A route declares one of the two, never both; ``None`` = the bound is not resolved per request.
    resolve_max_body_bytes: Callable[[Mapping[str, str]], Awaitable[int]] | None = None
    #: The model of each request body the route reads as another media type than JSON, by that media
    #: type; the JSON body is the route's ``request_model``.
    request_models_by_media_type: Mapping[str, type[BaseModel]] = field(default_factory=dict[str, type[BaseModel]])
    #: The ``413`` text the app's request-body limit answers past this route's own bound.
    #: ``None`` = the limit's own text naming the bound.
    max_body_refusal: str | None = None
    #: A per-route override of the rate-limit family a public route charges. ``None`` = the family is
    #: derived from the path. A route whose cost class differs from its path-siblings
    #: (an upload route sized separately from a message route) names its own family here, so its counter
    #: and budget stay disjoint from theirs.
    rate_limit_family: str | None = None
    #: The default flood-control budget of the route's rate-limit family. ``None`` = the app-wide
    #: default applies. Every public route of one family declares the same budget; an operator's
    #: per-family setting overrides it field by field.
    rate_limit_budget: RateLimitBudget | None = None
    #: Whether the operation changes this worker's own configuration or fleet: its edge holds the
    #: worker's exit from before the handler runs (``WriterExitScope.hold_exit``) and refuses it on a
    #: worker that decided to leave (``WorkerLeavingError``, 503).
    holds_writer_exit: bool = False
    #: Whether the route answers the leaving ``503`` (``{"error": …, "leaving": <reason>}``) without
    #: holding the writer's exit itself: it relays the refusal of a change it runs. A route that holds
    #: the writer's exit answers it too, whatever this says.
    answers_leaving: bool = False
    #: Whether the route answers the ``503`` of a change that landed whose completion is owed
    #: (``CompletionOwedError``): ``{"error": …, "completion_owed": true}``, published as landed
    #: rather than as a retriable refusal, and so not among ``error_statuses``.
    answers_completion_owed: bool = False


@dataclass(frozen=True)
class HostedUiPaths:
    """The page addresses of the hosted UI, as the deployment declares them.

    ``login_path``, ``oauth_callback_path``, ``connectors_path`` and ``authorize_path`` are
    same-origin paths; a claim link carries its token in the login page's
    ``#<claim_fragment_key>=`` fragment and an invite link in its ``?<invite_query_key>=`` query.
    ``authorize_path`` is the page where a person approves an application's request to sign in as them.
    """

    login_path: str
    claim_fragment_key: str
    invite_query_key: str
    oauth_callback_path: str
    connectors_path: str
    authorize_path: str


@runtime_checkable
class AppHttp(Protocol):
    """The HTTP application facet: middleware, route registration, and mount introspection."""

    def middleware(self, cls: type[Any] | None = None, **options: Any) -> Callable[..., Any]:
        """Register a middleware on the application."""
        ...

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
        """Register a Starlette handler AND its self-describing route metadata.

        The metadata is the single source of truth the OpenAPI 3.1 emitter and its
        coverage gate consume, so every registration MUST describe itself:

        * ``door`` — the registry name of the door the route is entered through
          (required). A door the registry does not hold, or one whose declared
          ``identity`` contradicts the route's resolved publicness (a public route
          under a ``caller`` door, an authenticated route under a ``public`` door),
          is a registration error.
        * ``summary`` — a one-line operation summary (required, non-empty).
        * ``tags`` — at least one OpenAPI tag grouping the route (required).
        * ``response_model`` — the pydantic model (any ``BaseModel``, ``RootModel``
          included) describing the success body. Required — there is no default, so a
          route cannot silently omit it. By default the model is wrapped in the
          ``{"data": ...}`` success envelope; a route that answers a RAW top-level body
          passes ``enveloped=False`` (see below). ``None`` is legal ONLY together with a
          non-blank ``no_body_reason``: the two states are mutually exclusive — a route
          declares a typed body OR a reasoned no-body, never both and never neither.
        * ``enveloped`` — whether the JSON success body is wrapped in the
          ``{"data": <response_model>}`` envelope (the default, ``True``) or is the
          model's schema DIRECTLY at the top level (``False``, a raw non-enveloped
          body). ``enveloped=False`` REQUIRES a ``response_model``: an unwrapped body
          still needs a real model, so a bare ``None`` under it is a registration error.
        * ``no_body_reason`` — the required-when-``response_model`` is ``None``
          justification for a route that serves no ``{"data": <model>}`` JSON body
          (a redirect, a raw/streaming/asset response, a vendor webhook 200, or a
          raw non-enveloped body the envelope emitter cannot describe). Passing it
          alongside a ``response_model``, or omitting it when ``response_model`` is
          ``None``, is a registration error.
        * ``success_media_types`` — the media types each method's success body is
          published under, keyed by the route's upper-cased methods; each value is a
          non-empty tuple. A method left out (or ``None``, the default) publishes
          ``application/json``. A key outside the route's methods, an empty tuple, or
          a non-JSON type on an ``enveloped=False`` route is a registration error.
        * ``request_model`` — the pydantic model of the JSON request body; ``None`` for a
          route that reads none. A body of another media type is declared in ``declared``
          (``request_models_by_media_type``); a route that reads a body declares its model
          in one of the two, or in both.
        * ``query_model`` — the pydantic model whose fields are published as ``in:
          query`` parameters for ANY method, additive to ``request_model``. A read
          door's ``request_model`` already emits as query, so this is the only way a
          WRITE-method door documents the query it reads at the edge; ``None`` (the
          default) publishes no query model.
        * ``authed`` — whether the route requires the api key; emitted as the
          ``security`` requirement. ``None`` (the default) defers to the runtime:
          a core route resolves to ``True``, a declared plugin route to the
          negation of its ``tai-plugin.yml`` ``public`` flag. Passing an explicit
          bool from a declared plugin route module is a registration error — the
          declaration is the single source of that decision.
        * ``destructive`` — whether the route mutates in a way flagged as
          destructive (default ``False``); emitted as ``x-destructive``.
        * ``action`` — the route's authorization character (a :data:`RouteAction`).
          Every authed route declares one; an authed route without one is a
          registration error. ``read`` takes only ``GET`` / ``HEAD`` / ``OPTIONS``
          and ``write`` only ``POST`` / ``PUT`` / ``PATCH`` / ``DELETE``; another
          method under either, and ``fenced`` or ``secret`` on a public route, is a
          registration error. A public route may leave it ``None`` (the default): no
          gate reads its class, which the surface derives from the HTTP methods.
        * ``self_service`` — whether this route is a caller SELF-SERVICE surface
          (default ``False``): one a non-admin role may invoke even under an
          otherwise admin-gated prefix (an own-credential change under
          ``/api/auth``).
        * ``any_authenticated`` — whether this route is reachable by ANY authenticated
          identity whatever its scopes and whatever the route table maps (an
          identity-introspection route); the base-tier jq still applies; an
          unauthenticated caller is denied 401. Requires the route to be authenticated.
        * ``pre_auth`` — whether this route is a pre-authentication surface (login,
          recovery, claim exchange): presented credentials are NOT verified, so a stale
          credential can never lock a caller out of the door that replaces it; the route
          is public and no policy layer runs. Requires the route to be public. A declared
          plugin route passes either flag itself; a flag contradicting the route's
          publicness is a registration error.
        * ``declared`` — the route's behavioral OpenAPI properties (a
          :class:`DeclaredRouteMetadata`): its ``reload_gated`` / ``reads_body`` /
          error statuses / success status. A route in the ``/api/*`` spec surface
          declares these (the operations adapter passes its operation's metadata, a
          native handler passes its own); ``None`` (the default) records trivial
          defaults for a route outside the spec surface, whose behavioral metadata
          is never emitted. A route MAY also declare its own ``max_body_bytes`` (a
          per-route request body cap the app's request-body limit honours; default
          ``None`` defers to the app cap), or ``resolve_max_body_bytes`` in its place (the
          cap resolved per request from the path parameters; declaring both is a
          registration error), and the ``max_body_refusal`` text answered past it, its
          ``request_models_by_media_type`` (the model of each body it reads as another media
          type than JSON; default none),
          its own ``rate_limit_family`` (the
          rate-limit family the door charges; default ``None`` defers to the
          path-derived family) and its family's ``rate_limit_budget`` (a
          :class:`RateLimitBudget`; default ``None`` defers to the app-wide default).
          A ``reload_gated`` route answers the retriable reload ``503`` while a config
          reload holds the gate; the surface enforces it around the handler.

        The handler's narrative docstring becomes the operation description.
        """
        ...

    def use_raw_path_key(self, path_prefix: str) -> None:
        """Match already-registered routes under ``path_prefix`` against the raw (undecoded) request path.

        A path parameter whose values carry ``/`` (a state record's ``{key}``, addressed as one
        percent-encoded segment) stays ONE segment instead of splitting once the ASGI server has
        decoded ``%2F``; the matched parameters are decoded once after the match. Called AFTER the
        routes are registered, over their shared prefix, so it covers a family of doors at one seam. A
        no-op where no route table is served (the offline spec harness).
        """
        ...

    def mount_base(self) -> str:
        """The resolved absolute mount base of the declared plugin route module importing now.

        ``/api/`` + the item's mount base, no trailing slash (e.g. ``/api/channels/telegram``).

        Callable ONLY while a declared plugin route module imports — the mount
        binding is present then. A module captures this value at import for later
        use (a startup hook building an external webhook URL, a login descriptor's
        self-referential path) so a remapped base is followed instead of a
        hardcoded default. Called with no binding present — a core or
        operator-authored module — it raises: those modules own no declared mount.
        """
        ...

    def public_base_url(self) -> str | None:
        """The deployment's public address as the deployment declares it (``TAI_PUBLIC_BASE_URL``).

        Normalised (scheme and host lower-cased, a default port dropped), with no trailing
        slash, so a path joins it directly (``f"{base}{mount_base}/inbound"``); ``None`` while
        the deployment declares none. A component that hands a vendor an absolute URL of this
        deployment (a webhook registration, a redirect URI) builds it from this value.
        """
        ...

    def hosted_ui(self) -> HostedUiPaths:
        """The page addresses of the hosted UI, as the deployment declares them."""
        ...
