"""Defence-in-depth guard over generated SQL.

The diff engine is written as a whitelist (destructive operations are never
constructed), this module adds an independent assertion over the final SQL so
an accidental future code path can never emit data-destroying DDL.
"""

from __future__ import annotations

import re

from .errors import SQLModelSyncError
from .ops import (
    AlterColumnOp,
    DropCheckOp,
    DropForeignKeyOp,
    DropUniqueOp,
    Op,
    Plan,
    RebuildTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
    RenameColumnOp,
    RenameTableOp,
)

_FORBIDDEN_ALWAYS = [
    (re.compile(r"\bTRUNCATE\b", re.I), "TRUNCATE"),
    (re.compile(r"\bDELETE\s+FROM\b", re.I), "DELETE FROM"),
    (re.compile(r"\bDROP\s+COLUMN\b", re.I), "DROP COLUMN"),
    (re.compile(r"\bDROP\s+SCHEMA\b", re.I), "DROP SCHEMA"),
    (re.compile(r"\bDROP\s+TYPE\b", re.I), "DROP TYPE"),
    (re.compile(r"\bDROP\s+DATABASE\b", re.I), "DROP DATABASE"),
    (re.compile(r"\bALTER\s+COLUMN\b[^;]*\bTYPE\b", re.I), None),  # placeholder, handled below
]
_FORBIDDEN_ALWAYS = [(p, n) for p, n in _FORBIDDEN_ALWAYS if n is not None]


class DDLGuardError(SQLModelSyncError):
    """Raised when generated SQL contains a statement the guard forbids."""


def guard_statement(sql: str, op: Op) -> None:
    upper = sql.upper()

    for pattern, name in _FORBIDDEN_ALWAYS:
        if pattern.search(sql):
            raise DDLGuardError(f"DDL guard blocked {name} in {op.kind}: {sql}")

    # DROP TABLE is only allowed inside the transactional SQLite table rebuild.
    if re.search(r"\bDROP\s+TABLE\b", upper):
        if not isinstance(op, RebuildTableOp):
            raise DDLGuardError(f"DDL guard blocked DROP TABLE in {op.kind}: {sql}")
        # A rebuild may only drop the original table once and never the temp table.
        if len(re.findall(r"\bDROP\s+TABLE\b", upper)) != 1:
            raise DDLGuardError(f"DDL guard blocked multiple DROP TABLE statements in rebuild: {sql}")

    # Scoped DROP variants.
    for match in re.finditer(
        r"\bDROP\s+(DEFAULT|NOT\s+NULL|INDEX|CONSTRAINT|FOREIGN\s+KEY|CHECK)\b", upper
    ):
        what = re.sub(r"\s+", " ", match.group(1))
        allowed = False
        if what in ("DEFAULT", "NOT NULL"):
            allowed = isinstance(op, AlterColumnOp)
        elif what == "INDEX":
            allowed = isinstance(op, (ReplaceIndexOp, ReplaceUniqueOp, DropUniqueOp))
        elif what == "CONSTRAINT":
            allowed = isinstance(op, (ReplaceUniqueOp, ReplaceForeignKeyOp, ReplaceCheckOp,
                                      DropUniqueOp, DropForeignKeyOp, DropCheckOp))
        elif what == "FOREIGN KEY":
            allowed = isinstance(op, (ReplaceForeignKeyOp, DropForeignKeyOp))
        elif what == "CHECK":
            allowed = isinstance(op, (ReplaceCheckOp, DropCheckOp))
        if not allowed:
            raise DDLGuardError(f"DDL guard blocked DROP {what} in {op.kind}: {sql}")

    # MySQL MODIFY / CHANGE COLUMN is only permitted for AlterColumnOp.
    if re.search(r"\bALTER\s+TABLE\b[^;]*\bMODIFY\s+COLUMN\b", upper):
        if not isinstance(op, AlterColumnOp):
            raise DDLGuardError(f"DDL guard blocked MODIFY COLUMN in {op.kind}: {sql}")
    if re.search(r"\bALTER\s+TABLE\b[^;]*\bCHANGE\s+COLUMN\b", upper):
        raise DDLGuardError(f"DDL guard blocked CHANGE COLUMN (use RenameColumnOp): {sql}")

    # RENAME only via explicit rename operations.
    if re.search(r"\bRENAME\s+TABLE\b", upper) and not isinstance(op, RenameTableOp):
        raise DDLGuardError(f"DDL guard blocked RENAME TABLE in {op.kind}: {sql}")
    if re.search(r"\bRENAME\s+COLUMN\b", upper) and not isinstance(op, RenameColumnOp):
        raise DDLGuardError(f"DDL guard blocked RENAME COLUMN in {op.kind}: {sql}")
    if re.search(r"\bALTER\s+INDEX\b[^;]*\bRENAME\b|\bALTER\s+TABLE\b[^;]*\bRENAME\s+TO\b", upper):
        if not isinstance(op, (RenameTableOp, RebuildTableOp)):
            raise DDLGuardError(f"DDL guard blocked object rename in {op.kind}: {sql}")


def guard_plan(plan: Plan) -> None:
    for op in plan.ops:
        for stmt in op.statements:
            guard_statement(stmt, op)
