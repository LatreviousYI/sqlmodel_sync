"""sqlmodel-sync: additive, lossless schema synchronisation for SQLModel."""

from .api import async_sync_schema, sync_schema
from .errors import (
    SQLModelSyncError,
    SyncBlockedError,
    SyncExecutionError,
    SyncLockError,
    UnsupportedChangeError,
)
from .guard import DDLGuardError
from .ir import (
    CheckConstraintIR,
    ColumnIR,
    EnumIR,
    ForeignKeyIR,
    IndexIR,
    SchemaIR,
    TableIR,
    TypeInfo,
    UniqueConstraintIR,
)
from .ops import Level, Notice, Op, Plan, SkippedChange
from .policy import Policy
from .result import SyncResult

__version__ = "0.1.0"

__all__ = [
    "sync_schema",
    "async_sync_schema",
    "Policy",
    "SyncResult",
    "SchemaIR",
    "TableIR",
    "ColumnIR",
    "IndexIR",
    "UniqueConstraintIR",
    "ForeignKeyIR",
    "CheckConstraintIR",
    "EnumIR",
    "TypeInfo",
    "Op",
    "Plan",
    "Level",
    "Notice",
    "SkippedChange",
    "SQLModelSyncError",
    "SyncBlockedError",
    "SyncExecutionError",
    "SyncLockError",
    "UnsupportedChangeError",
    "DDLGuardError",
]
