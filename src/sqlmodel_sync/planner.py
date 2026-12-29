"""Plan finalisation: render SQL, attach prechecks and order operations."""

from __future__ import annotations

from .dialect.base import BaseDialect
from .errors import UnsupportedChangeError
from .ops import (
    AddCheckOp,
    AddColumnOp,
    AddEnumValueOp,
    AddForeignKeyOp,
    AddUniqueOp,
    AlterColumnOp,
    CreateEnumOp,
    CreateIndexOp,
    CreateTableOp,
    DropCheckOp,
    DropForeignKeyOp,
    DropUniqueOp,
    Op,
    Plan,
    RebuildTableOp,
    RenameColumnOp,
    RenameTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
    SetTableCommentOp,
    SkippedChange,
    ValidateConstraintOp,
)
from .policy import Policy
from .precheck import build_prechecks

_ORDER = (
    CreateEnumOp,
    AddEnumValueOp,
    RenameTableOp,
    CreateTableOp,
    SetTableCommentOp,
    RenameColumnOp,
    AddColumnOp,
    AlterColumnOp,
    RebuildTableOp,
    DropForeignKeyOp,
    DropCheckOp,
    DropUniqueOp,
    CreateIndexOp,
    ReplaceIndexOp,
    AddUniqueOp,
    ReplaceUniqueOp,
    AddForeignKeyOp,
    ReplaceForeignKeyOp,
    AddCheckOp,
    ReplaceCheckOp,
    ValidateConstraintOp,
)


def _order_key(op: Op) -> tuple[int, int]:
    for i, cls in enumerate(_ORDER):
        if isinstance(op, cls):
            return i, 0
    return len(_ORDER), 0


def finalize_plan(plan: Plan, dialect: BaseDialect, policy: Policy | None = None) -> Plan:
    policy = policy or Policy()

    kept: list[Op] = []
    for op in plan.ops:
        try:
            dialect.render_op(op, policy)
        except UnsupportedChangeError as exc:
            plan.skipped.append(
                SkippedChange(op.level, op.table, op.describe(), str(exc))
            )
            continue
        kept.append(op)

    kept.sort(key=_order_key)
    for op in kept:
        build_prechecks(op, dialect, policy.max_block_sample, policy)
    plan.ops = kept
    return plan
