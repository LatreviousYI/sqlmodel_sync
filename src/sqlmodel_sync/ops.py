"""Operation objects produced by the diff engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from .ir import (
    CheckConstraintIR,
    ColumnIR,
    EnumIR,
    ForeignKeyIR,
    IndexIR,
    TableIR,
    UniqueConstraintIR,
)


class Level(IntEnum):
    ADD = 0          # A: additive, automatic
    MODIFY = 1       # M: provably lossless modification, automatic
    EXPLICIT = 2     # X: needs an explicit policy flag
    DESTRUCTIVE = 3  # D: never executed automatically

    @property
    def code(self) -> str:
        return {0: "A", 1: "M", 2: "X", 3: "D"}[int(self)]

    @property
    def label(self) -> str:
        return {
            0: "ADD",
            1: "MOD",
            2: "OPT",
            3: "IGNORE",
        }[int(self)]


@dataclass(frozen=True)
class Precheck:
    description: str
    sql: str
    sample_sql: str | None = None


@dataclass
class Op:
    level: Level = Level.ADD
    table: str | None = None
    status: str = "pending"  # pending | applied | already_exists | blocked | failed
    block_reason: str | None = None
    block_sample: str | None = None
    prechecks: list[Precheck] = field(default_factory=list)
    nontransactional: bool = False
    table_is_new: bool = False
    statements: list[str] = field(default_factory=list)

    @property
    def kind(self) -> str:
        return type(self).__name__.removesuffix("Op")

    def describe(self) -> str:  # pragma: no cover - overridden
        return self.kind


@dataclass
class CreateEnumOp(Op):
    enum: EnumIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.enum is not None
        return f"CREATE TYPE {self.enum.name} AS ENUM ({', '.join(self.enum.values)})"


@dataclass
class AddEnumValueOp(Op):
    enum_name: str = ""
    value: str = ""
    schema: str | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        return f"ADD VALUE {self.value!r} TO TYPE {self.enum_name}"


@dataclass
class RenameTableOp(Op):
    old_name: str = ""
    new_name: str = ""
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        return f"RENAME TABLE {self.old_name} -> {self.new_name}"


@dataclass
class CreateTableOp(Op):
    table: TableIR | None = None
    #: signatures of FKs that must not be inlined (cycles between new tables)
    skip_foreign_keys: tuple = ()
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.table is not None
        return f"CREATE TABLE {self.table.name}"


@dataclass
class AddColumnOp(Op):
    table_name: str = ""
    column: ColumnIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.column is not None
        return f"ADD COLUMN {self.table_name}.{self.column.name} {self.column.type.rendered}"


@dataclass
class RenameColumnOp(Op):
    table_name: str = ""
    old_name: str = ""
    new_name: str = ""
    level: Level = Level.MODIFY

    def describe(self) -> str:
        return f"RENAME COLUMN {self.table_name}.{self.old_name} -> {self.new_name}"


@dataclass
class AlterColumnOp(Op):
    table_name: str = ""
    old_column: ColumnIR | None = None
    new_column: ColumnIR | None = None
    changes: tuple[str, ...] = ()
    type_kind: str | None = None  # "widen" | "narrow" | "cast"
    level: Level = Level.MODIFY

    def describe(self) -> str:
        assert self.new_column is not None
        return f"ALTER COLUMN {self.table_name}.{self.new_column.name} ({', '.join(self.changes)})"


@dataclass
class RebuildTableOp(Op):
    """Recreate a table to apply changes SQLite cannot ALTER (opt-in)."""

    table_name: str = ""
    desired_table: TableIR | None = None
    actual_table: TableIR | None = None
    changes: tuple[str, ...] = ()
    drop_extra_constraints: bool = False
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        return f"REBUILD TABLE {self.table_name} ({', '.join(self.changes)})"


@dataclass
class CreateIndexOp(Op):
    table_name: str = ""
    index: IndexIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.index is not None
        return f"CREATE INDEX {self.index.name or '<auto>'} ON {self.table_name}"


@dataclass
class ReplaceIndexOp(Op):
    table_name: str = ""
    old_index: IndexIR | None = None
    new_index: IndexIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.new_index is not None
        return f"REPLACE INDEX {self.table_name}.{self.new_index.name}"


@dataclass
class AddUniqueOp(Op):
    table_name: str = ""
    constraint: UniqueConstraintIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.constraint is not None
        return f"ADD UNIQUE {self.table_name}({', '.join(self.constraint.columns)})"


@dataclass
class ReplaceUniqueOp(Op):
    table_name: str = ""
    old_constraint: UniqueConstraintIR | None = None
    new_constraint: UniqueConstraintIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.new_constraint is not None
        return f"REPLACE UNIQUE {self.table_name}({', '.join(self.new_constraint.columns)})"


@dataclass
class AddForeignKeyOp(Op):
    table_name: str = ""
    fk: ForeignKeyIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.fk is not None
        return (
            f"ADD FOREIGN KEY {self.table_name}({', '.join(self.fk.columns)}) "
            f"-> {self.fk.ref_table}({', '.join(self.fk.ref_columns)})"
        )


@dataclass
class ReplaceForeignKeyOp(Op):
    table_name: str = ""
    old_fk: ForeignKeyIR | None = None
    new_fk: ForeignKeyIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.new_fk is not None
        return f"REPLACE FOREIGN KEY {self.table_name}({', '.join(self.new_fk.columns)})"


@dataclass
class AddCheckOp(Op):
    table_name: str = ""
    check: CheckConstraintIR | None = None
    level: Level = Level.ADD

    def describe(self) -> str:
        assert self.check is not None
        return f"ADD CHECK {self.table_name} ({self.check.sqltext})"


@dataclass
class ReplaceCheckOp(Op):
    table_name: str = ""
    old_check: CheckConstraintIR | None = None
    new_check: CheckConstraintIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.new_check is not None
        return f"REPLACE CHECK {self.table_name} ({self.new_check.sqltext})"


@dataclass
class ValidateConstraintOp(Op):
    table_name: str = ""
    constraint_name: str = ""
    level: Level = Level.MODIFY

    def describe(self) -> str:
        return f"VALIDATE CONSTRAINT {self.table_name}.{self.constraint_name}"


@dataclass(frozen=True)
class SkippedChange:
    level: Level
    table: str | None
    change: str
    reason: str

    def describe(self) -> str:
        prefix = f"{self.table}: " if self.table else ""
        return f"{prefix}{self.change} -- {self.reason}"


@dataclass(frozen=True)
class Notice:
    kind: str
    message: str
    table: str | None = None

    def describe(self) -> str:
        prefix = f"{self.table}: " if self.table else ""
        return f"{prefix}{self.message}"


@dataclass
class Plan:
    ops: list[Op] = field(default_factory=list)
    skipped: list[SkippedChange] = field(default_factory=list)
    notices: list[Notice] = field(default_factory=list)
    desired_hash: str = ""
    actual_hash: str = ""
    dialect: str = ""

    @property
    def pending_ops(self) -> list[Op]:
        return [op for op in self.ops if op.status == "pending"]

    @property
    def blocked_ops(self) -> list[Op]:
        return [op for op in self.ops if op.status == "blocked"]

    @property
    def has_changes(self) -> bool:
        return bool(self.ops or self.skipped)

    def explain(self, *, include_sql: bool = True) -> str:
        lines: list[str] = []
        for op in self.ops:
            status = op.status.upper()
            tag = f"[{op.level.code} {op.level.label}]"
            if status == "PENDING":
                status = "PLAN"
            line = f"{tag} {status:<14} {op.describe()}"
            if op.block_reason:
                line += f"  # BLOCKED: {op.block_reason}"
            if op.statements and include_sql:
                for stmt in op.statements:
                    line += f"\n      {stmt}"
            lines.append(line)
        for skipped in self.skipped:
            tag = f"[{skipped.level.code} {skipped.level.label}]"
            lines.append(f"{tag} {'SKIP':<14} {skipped.describe()}")
        for notice in self.notices:
            lines.append(f"[!  NOTICE] {'':<14} {notice.describe()}")
        if not lines:
            return "No schema changes required."
        return "\n".join(lines)


def is_mutating(op: Op) -> bool:
    return isinstance(
        op,
        (
            CreateTableOp,
            AddColumnOp,
            RenameColumnOp,
            AlterColumnOp,
            RebuildTableOp,
            CreateIndexOp,
            ReplaceIndexOp,
            AddUniqueOp,
            ReplaceUniqueOp,
            AddForeignKeyOp,
            ReplaceForeignKeyOp,
            AddCheckOp,
            ReplaceCheckOp,
            RenameTableOp,
            DropUniqueOp,
            DropForeignKeyOp,
            DropCheckOp,
            CreateEnumOp,
            AddEnumValueOp,
            SetTableCommentOp,
            ValidateConstraintOp,
        ),
    )



@dataclass
class SetTableCommentOp(Op):
    table_name: str = ""
    comment: str | None = None
    level: Level = Level.MODIFY

    def describe(self) -> str:
        return f"SET TABLE COMMENT {self.table_name}"


@dataclass
class DropUniqueOp(Op):
    table_name: str = ""
    constraint: UniqueConstraintIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.constraint is not None
        return f"DROP UNIQUE {self.table_name}.{self.constraint.name}"


@dataclass
class DropForeignKeyOp(Op):
    table_name: str = ""
    fk: ForeignKeyIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.fk is not None
        return f"DROP FOREIGN KEY {self.table_name}.{self.fk.name}"


@dataclass
class DropCheckOp(Op):
    table_name: str = ""
    check: CheckConstraintIR | None = None
    level: Level = Level.EXPLICIT

    def describe(self) -> str:
        assert self.check is not None
        return f"DROP CHECK {self.table_name}.{self.check.name}"
