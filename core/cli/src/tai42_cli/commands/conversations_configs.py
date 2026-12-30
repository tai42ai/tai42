"""The ``tai conversations config-*`` commands — the per-target conversation configs.

Thin wrappers over the authed ``/api/conversation-configs*`` routes. A config, keyed by
``(target_kind, target_name)``, holds the multichannel opt-in, the first-contact greeting
and the state binding of the agent, tool or session a conversation route reaches.
"""

from __future__ import annotations

from typing import Annotated

import typer

from tai42_cli.client import NotFoundError
from tai42_cli.commands._common import app_context, covers, emit_records, emit_result, seg
from tai42_cli.commands._conversation_config_body import ConfigFieldOptions, config_put_body
from tai42_cli.commands._state_binding_options import StateBindingFileOption, StateBindingOption

app = typer.Typer()


@app.command("config-list")
@covers(("GET", "/api/conversation-configs"))
def list_configs(ctx: typer.Context) -> None:
    """List the per-target conversation configs (multichannel opt-in, first-contact greeting, state binding).

    Example: ``tai conversations config-list``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get("/api/conversation-configs")
    emit_records(ctx_obj, data, route=("GET", "/api/conversation-configs"))


@app.command("config-get")
@covers(("GET", "/api/conversation-configs/{target_kind}/{target_name}"))
def get_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session'.")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name.")],
) -> None:
    """Show one per-target conversation config by (target_kind, target_name).

    Example: ``tai conversations config-get agent assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.get(f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}")
    emit_result(ctx_obj, data)


@app.command("config-set")
@covers(
    ("GET", "/api/conversation-configs/{target_kind}/{target_name}"),
    ("PUT", "/api/conversation-configs/{target_kind}/{target_name}"),
)
def set_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session' (must exist).")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name (must exist).")],
    multichannel: Annotated[
        bool | None,
        typer.Option("--multichannel/--no-multichannel", help="Opt the target into person linking, or out of it."),
    ] = None,
    greeting_template: Annotated[
        str | None,
        typer.Option(
            "--greeting-template",
            help="First-contact greeting, sent with --multichannel on; may reference the {pairing_code} placeholder.",
        ),
    ] = None,
    clear_greeting_template: Annotated[
        bool, typer.Option("--clear-greeting-template", help="Remove the greeting (no first-contact greeting).")
    ] = False,
    state_binding: StateBindingOption = None,
    state_binding_file: StateBindingFileOption = None,
    clear_state_binding: Annotated[
        bool, typer.Option("--clear-state-binding", help="Remove the config's state binding.")
    ] = False,
) -> None:
    r"""Create a per-target conversation config, or change the given fields of an existing one.

    Each option sets its field; an omitted option keeps the stored value, and a ``--clear-*``
    option removes it. A config that does not exist yet is created from the given fields
    (``created`` is ``true``), the rest at their defaults. The target must EXIST.
    ``--greeting-template`` may reference at most the ``{pairing_code}`` placeholder.
    ``--state-binding`` (or ``--state-binding-file``) is the binding the route applies
    around each turn of its target, whatever the target's kind.

    Example: ``tai conversations config-set agent assistant --multichannel \
    --greeting-template 'Hi! Pair another channel with {pairing_code}'``

    Example: ``tai conversations config-set tool relay --state-binding \
    '{"states":[{"state":"status","updates":[{"template_jq":"status.set"}]}]}'``
    """
    changed = ConfigFieldOptions(
        multichannel=multichannel,
        greeting_template=greeting_template,
        clear_greeting_template=clear_greeting_template,
        state_binding=state_binding,
        state_binding_file=state_binding_file,
        clear_state_binding=clear_state_binding,
    ).changed_fields()
    ctx_obj = app_context(ctx)
    path = f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}"
    with ctx_obj.client() as client:
        try:
            stored = client.get(path)
        except NotFoundError:
            stored = None
        data = client.put(path, json=config_put_body(stored, changed))
    emit_result(ctx_obj, data)


@app.command("config-delete")
@covers(("DELETE", "/api/conversation-configs/{target_kind}/{target_name}"))
def delete_config(
    ctx: typer.Context,
    target_kind: Annotated[str, typer.Argument(help="Target kind: 'agent', 'tool' or 'session'.")],
    target_name: Annotated[str, typer.Argument(help="The agent, tool or session name.")],
) -> None:
    """Delete a per-target conversation config by (target_kind, target_name).

    Example: ``tai conversations config-delete agent assistant``
    """
    ctx_obj = app_context(ctx)
    with ctx_obj.client() as client:
        data = client.delete(f"/api/conversation-configs/{seg(target_kind)}/{seg(target_name)}")
    emit_result(ctx_obj, data)
