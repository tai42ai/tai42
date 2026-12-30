"""Core process settings and app-argument settings for the MCP server."""

from typing import Literal

from pydantic import Field
from pydantic_settings import SettingsConfigDict
from tai42_contract.app import DEFAULT_LOCAL_PORT
from tai42_contract.sandbox import SandboxIsolation
from tai42_kit.settings import TaiBaseSettings

from tai42_skeleton.settings.mcp_settings import OWN_OF_AN_MCP_SERVER


class CoreSettings(TaiBaseSettings):
    """Core process settings, read from the ``TAI_MCP_`` env prefix."""

    model_config = SettingsConfigDict(
        env_prefix="TAI_MCP_",
    )
    # TAI_MANIFEST_PATH is the single manifest-location env var: it feeds the
    # CLI's --manifest-path default (through the settings cache) and the config
    # file manager's manifest path (read per call). Deployment-spec identity (a
    # launcher-set bootstrap path) — a profile can never carry it, so it is
    # excluded from the reload boundary.
    manifest_path: str | None = Field(
        default=None,
        validation_alias="TAI_MANIFEST_PATH",
        description=(
            "The manifest file the server loads. Unset, the file config mode reads "
            "<config dir>/manifest.yml; `tai serve` and `tai setup --recover` require --manifest-path; "
            "`tai config lint` skips the manifest check unless a file is given."
        ),
        json_schema_extra={"reload": "excluded"},
    )
    # The backend selection binds pooled resources built at boot; a change
    # converges through a process recycle, not an in-process flip.
    backend: str | None = Field(
        default=None,
        json_schema_extra={"reload": "recycle"},
        description=(
            "Name of the execution backend, shown in the error when none is configured; the manifest's backend_module "
            "selects the backend itself."
        ),
    )
    # Security-as-config: the four PLATFORM-owned sandbox policy knobs the skeleton
    # resolves into one ``SandboxPolicy`` and binds to the kit session-create
    # chokepoint at provider registration. ALL FOUR are recycle-class: the policy is
    # bound ONCE at registration and never re-bound on a hot apply, so a hot change
    # would leave the kit enforcing the boot snapshot while the identity door reports
    # the new value — recycle re-imports the scalar ``sandbox_module`` and re-binds
    # the freshly-resolved policy, keeping enforcement and the door consistent.
    # ``sandbox_egress`` is the network CEILING (default OPEN); ``sandbox_isolation``
    # is the strength FLOOR; ``sandbox_scrub_transcript`` is carried for the consumer
    # to apply (off by default); ``sandbox_durable`` gates whether a persistent
    # session is permitted at all.
    sandbox_egress: Literal["none", "internal", "egress"] = Field(
        default="egress",
        json_schema_extra={"reload": "recycle"},
        description=(
            "Most network access a sandbox session may have: none, internal (private network only) or egress "
            "(outbound internet)."
        ),
    )
    sandbox_isolation: SandboxIsolation = Field(
        default="container",
        json_schema_extra={"reload": "recycle"},
        description="Least isolation a sandbox session must have: none (runs on the host), container or vm.",
    )
    sandbox_scrub_transcript: bool = Field(
        default=False,
        json_schema_extra={"reload": "recycle"},
        description=(
            "Whether sandbox transcripts are scrubbed of sensitive values before they are kept; applied by the "
            "component that records them."
        ),
    )
    sandbox_durable: bool = Field(
        default=True,
        json_schema_extra={"reload": "recycle"},
        description="Whether a sandbox session may keep a persistent workspace that outlives it.",
    )
    mcp_probe_timeout: float = Field(
        default=15.0,
        gt=0,
        json_schema_extra=OWN_OF_AN_MCP_SERVER,
        description=(
            "Seconds an MCP server start (connect and list its tools) may take before it is stopped and the server is "
            "marked unavailable. Connecting an account waits this long for its server's tools; a start still running "
            "then carries on in the background."
        ),
    )
    # How long a RELOAD (an epoch rebuild) WAITS for a server start, kept SHORT and
    # separate from the start budget: a reload runs while the fleet is live and holds
    # the reload gate, so waiting the whole start budget for a slow or unreachable
    # server would stall every reload-gated write and fleet-reload convergence. It
    # bounds only the wait and never tears a start down: a start still in progress
    # when it ends is recorded ``starting``, goes on up to the server's own start
    # timeout where it sets one, else ``mcp_probe_timeout``, and binds once its
    # start lists its tools — degraded-but-live, never a stalled fleet. With no
    # serving loop running to apply a late outcome on, the whole start budget is
    # waited instead.
    mcp_reload_probe_timeout: float = Field(
        default=3.0,
        gt=0,
        description=(
            "Seconds a settings reload waits for an MCP server to start; a start still running then carries on in the "
            "background and the server joins once it is up."
        ),
    )
    mcp_reprobe_initial_seconds: float = Field(
        default=30.0,
        gt=0,
        description=(
            "Seconds between retries of MCP servers that failed to start; the wait doubles while they stay down and "
            "resets when one recovers."
        ),
    )
    mcp_reprobe_max_seconds: float = Field(
        default=600.0, gt=0, description="Longest wait in seconds between retries of MCP servers that failed to start."
    )


class AppArgsSettings(TaiBaseSettings):
    """App-argument settings, read from the ``APP_ARGS_`` env prefix."""

    model_config = SettingsConfigDict(
        env_prefix="APP_ARGS_",
    )

    transport: str = Field(
        default="http",
        json_schema_extra={"reload": "excluded"},
        description=(
            "MCP transport the server speaks: http or streamable-http (the same transport), sse, or stdio; "
            "tai serve --transport overrides it."
        ),
    )
    host: str = Field(
        default="127.0.0.1", json_schema_extra={"reload": "excluded"}, description="Address the server listens on."
    )
    # The CLI's default ``--server`` URL binds the same constant, so a default
    # ``tai serve`` and the default remote target cannot drift.
    port: int = Field(
        default=DEFAULT_LOCAL_PORT, json_schema_extra={"reload": "excluded"}, description="Port the server listens on."
    )
    uds: str | None = Field(
        default=None,
        json_schema_extra={"reload": "excluded"},
        description=(
            "Path of a Unix socket the server listens on instead of a host and port; unset uses the host and port."
        ),
    )

    # uvicorn's graceful-shutdown budget (seconds): on SIGTERM uvicorn force-
    # completes in-flight requests within this window instead of waiting
    # indefinitely, so the lifespan teardown always runs. A served worker ends its
    # event streams itself once its in-flight replies are written
    # (``app/serve_exit.py``); this window is the cap on that wait too. It caps
    # the server's own stop phase only: the app's lifespan shutdown runs after it,
    # within the bounds its modules declare, so the window is one part of the drain
    # a leaving serve worker announces to a fleet restart. A request still
    # running a fleet restart when the cap ends is cancelled, the restart with
    # it. A shipped ``--timeout-graceful-shutdown`` CLI extra-arg overrides this
    # default. Must be positive. The ``tai serve`` launcher reads it once to build the uvicorn
    # config it hands to every worker it spawns or respawns, so only a launcher
    # restart changes it — excluded, like the bind fields.
    timeout_graceful_shutdown: int = Field(
        default=10,
        gt=0,
        json_schema_extra={"reload": "excluded"},
        description=(
            "Seconds the server lets requests in flight finish on shutdown before it cancels them; a "
            "--timeout-graceful-shutdown argument to tai serve overrides it."
        ),
    )
