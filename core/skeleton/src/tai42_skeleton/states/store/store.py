"""The composed Postgres store over the subject-keyed record substrate's tables."""

from __future__ import annotations

from tai42_skeleton.states.outbox.store import _OutboxStore

from .attachments import _AttachmentStore
from .connection import _StoreConnection
from .declarations import _DeclarationStore
from .migrations import _MigrationStore
from .queries import _RecordQueryStore
from .records import _RecordReadStore
from .restore import _RestoreStore
from .retention import _RetentionStore
from .schema_change import _SchemaChangeStore
from .templates import _TemplateStore
from .writes import _RecordWriteStore


class PostgresStatesStore(
    _StoreConnection,
    _SchemaChangeStore,
    _DeclarationStore,
    _TemplateStore,
    _AttachmentStore,
    _RecordReadStore,
    _RecordWriteStore,
    _MigrationStore,
    _RecordQueryStore,
    _RestoreStore,
    _RetentionStore,
    _OutboxStore,
):
    """One class over the record substrate's tables, composed from the per-table concern mixins.

    It holds no instance state: each method opens its own pooled connection, and a
    multi-statement operation runs in one explicit transaction. A caller that must span
    several writes atomically opens :meth:`begin` and threads the yielded connection into
    the write methods' ``conn`` parameter — they join that transaction instead of opening
    their own. A mixin method reaches a sibling table's method through the composed instance.
    """
