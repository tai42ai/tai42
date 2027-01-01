"""The platform's own attach reconciler and the reconcile engine.

On a declarations update of a template that declares ``reconcile``, the platform settles the
state's open records against the new declarations through the template's ``reconcile``
contract — collecting orphaned items across the state, then (given ``options.close``) closing
them with the template's ``close`` jq. No template concept enters this body.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from tai42_contract.app import tai42_app
from tai42_contract.states.consumer_seams import AttachReconcileContext
from tai42_contract.states.errors import (
    InvalidPathError,
    RegimeViolationError,
    TemplateValidationError,
    ValueValidationError,
)
from tai42_contract.states.models import StateSubject, StateTemplateReconcile
from tai42_contract.template import TemplatedText, TemplateRenderError
from tai42_kit.states.template_jq import rebase_op, record_subtree
from tai42_kit.states.templates import (
    RECONCILE_JQ_VARIABLES,
    validate_reconcile_input,
    validate_template,
)
from tai42_kit.utils.data.jq_errors import JqProgramError
from tai42_kit.utils.data.jq_library_provider import bound_view
from tai42_kit.utils.data.jq_util import run_jq_first

from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.reconcile_support import (
    _RECONCILE_ORIGIN,
    _RECONCILE_PAGE,
    _reconcile_orphans_extra,
    _reconcile_refusal,
)
from tai42_skeleton.template.stored_uses import TextHolder, held_by

# The ``options`` key holding the close input; its presence is the directive to close.
_CLOSE_OPTION = "close"


class _ReconcileMixin(_StatesServiceBase):
    async def _reconcile_template_records(self, context: AttachReconcileContext, owner: str) -> None:
        """The platform's own attach reconciler, run at every attach door.

        On a declarations update of a template that declares ``reconcile``, it settles the state's open
        records against the new declarations — a no-op on a first attach (no previous declarations) or a
        template without ``reconcile``. ``options.close`` is admitted against the template's
        ``reconcile.input`` whether or not anything orphans. An update that orphans is refused with the
        orphans listed, unless ``options.close`` is given, which closes them. Its programs render with the
        right of ``owner``, the template's, and run in ``owner``'s view.
        """
        previous = context.previous_declarations
        if previous is None:
            return
        resolved_body, _by_id = await self._resolve_template_body(
            context.template.name, context.template.model_dump(by_alias=True), owner
        )
        template = validate_template(resolved_body)
        if template.reconcile is None:
            return
        reconcile, holder = template.reconcile, held_by(owner)
        async with bound_view(owner):
            closing = _CLOSE_OPTION in context.options
            if closing:
                await validate_reconcile_input(
                    template,
                    context.options[_CLOSE_OPTION],
                    state=context.state,
                    parameters=context.parameters,
                    declarations=context.new_declarations,
                    previous=previous,
                    render=partial(tai42_app.storage.resource_manager.render_held_text, holder=holder),
                )
            orphans = await self._collect_reconcile_orphans(context, reconcile, holder)
            if not orphans:
                return
            if not closing:
                raise TemplateValidationError(
                    _reconcile_refusal(context, orphans), extra=_reconcile_orphans_extra(orphans)
                )
            await self._close_reconcile_orphans(context, reconcile, holder, orphans)

    async def _collect_reconcile_orphans(
        self, context: AttachReconcileContext, reconcile: StateTemplateReconcile, holder: TextHolder
    ) -> list[tuple[StateSubject, dict[str, Any]]]:
        """The keyset-paged scan gathering the items the new declarations no longer cover.

        Reads each subject's subtree and returns ``(subject, item)`` pairs.
        """
        orphans: list[tuple[StateSubject, dict[str, Any]]] = []
        cursor: str | None = None
        while True:
            page = await context.records.list_subjects(limit=_RECONCILE_PAGE, cursor=cursor)
            for entry in page["subjects"]:
                subject = StateSubject(**entry["subject"])
                view = await context.records.read(subject)
                if view is None:
                    continue
                subtree = record_subtree(view.data, context.path)
                items = await self._run_reconcile_jq(context, "orphans", reconcile.orphans, holder, subtree)
                orphans.extend((subject, item) for item in _orphan_items(context.template.name, items))
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        return orphans

    async def _close_reconcile_orphans(
        self,
        context: AttachReconcileContext,
        reconcile: StateTemplateReconcile,
        holder: TextHolder,
        orphans: list[tuple[StateSubject, dict[str, Any]]],
    ) -> None:
        """Run the ``close`` jq per orphan, over the record the previous close left, and apply its ops.

        Ops the program got wrong — malformed, or refused by the record's write regime or schema — are
        the template's refusal; any other fault of the write propagates.
        """
        for subject, item in orphans:
            current = await context.records.read(subject)
            subtree = record_subtree(None if current is None else current.data, context.path)
            ops = await self._run_reconcile_jq(
                context, "close", reconcile.close, holder, subtree, item, context.options[_CLOSE_OPTION]
            )
            if not isinstance(ops, list):
                raise TemplateValidationError(
                    f"template {context.template.name!r} reconcile close must return a list of ops, "
                    f"got {type(ops).__name__}"
                )
            try:
                rebased = [rebase_op(op, context.path) for op in ops]
                await context.records.apply(subject, rebased, origin=_RECONCILE_ORIGIN)
            except (InvalidPathError, RegimeViolationError, ValueValidationError) as exc:
                raise TemplateValidationError(
                    f"template {context.template.name!r} reconcile close returned ops that cannot be applied to "
                    f"[{subject.kind}:{subject.key}]: {exc}"
                ) from exc

    async def _run_reconcile_jq(
        self,
        context: AttachReconcileContext,
        label: str,
        text: TemplatedText,
        holder: TextHolder,
        subtree: dict[str, Any],
        *values: Any,
    ) -> Any:
        """One reconcile jq program over a record's attached subtree.

        The context's parameters, new and previous declarations, then ``values``, line up with the
        label's names in :data:`RECONCILE_JQ_VARIABLES`, the names its program was compiled with; each
        is bound as ``$name``.

        Its body is a templated text rendered to jq text IMMEDIATELY before it runs — a body whose stored
        resource cannot be fetched, or that cannot be rendered, is a LOUD refusal naming the program. The
        program's failure (:class:`JqProgramError`) is the same loud refusal carrying the seam's text; a
        compute-pool fault is not the program's and propagates as raised.
        """
        program = f"template {context.template.name!r} reconcile {label}"
        try:
            expr = await tai42_app.storage.resource_manager.render_held_text(text, holder)
        except TemplateRenderError as exc:
            raise TemplateValidationError(f"{program} {exc}") from exc
        bound = (context.parameters, context.new_declarations, context.previous_declarations, *values)
        variables = dict(zip(RECONCILE_JQ_VARIABLES[label], bound, strict=True))
        try:
            return await run_jq_first(expr, subtree, variables=variables)
        except JqProgramError as exc:
            raise TemplateValidationError(f"{program} failed to evaluate: {exc}") from exc


def _orphan_items(template_name: str, result: Any) -> list[dict[str, Any]]:
    """The ``orphans`` program's result: a list of objects, each with a string ``id`` and a string ``label``."""
    refusal = f"template {template_name!r} reconcile orphans must return a list of {{id, label}} objects, got "
    if not isinstance(result, list):
        raise TemplateValidationError(f"{refusal}{type(result).__name__}")
    for item in result:
        for key in ("id", "label"):
            if not isinstance(item, dict) or not isinstance(item.get(key), str):
                raise TemplateValidationError(f"{refusal}an item without a string {key!r}")
    return result
