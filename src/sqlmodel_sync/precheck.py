"""Read-only prechecks that decide whether a modification is provably lossless."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .dialect.base import BaseDialect
from .ir import ColumnIR, ForeignKeyIR, IndexIR, TableIR, UniqueConstraintIR
from .ops import (
    AddCheckOp,
    AddColumnOp,
    AddForeignKeyOp,
    AddUniqueOp,
    AlterColumnOp,
    CreateIndexOp,
    Op,
    Precheck,
    RebuildTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
)
from .policy import Policy
from .types import compare_types


def build_prechecks(
    op: Op, dialect: BaseDialect, max_sample: int = 3, policy: Policy | None = None
) -> list[Precheck]:
    pcs: list[Precheck] = []
    if getattr(op, "table_is_new", False):
        # Tables created in this very plan are empty when their indexes and
        # deferred foreign keys are applied, so data prechecks are unnecessary.
        op.prechecks = []
        return []
    if getattr(op, "table_is_new", False):
        # Tables created in this very plan are empty when their indexes and
        # deferred foreign keys are applied, so data prechecks are unnecessary.
        op.prechecks = []
        return []
    if isinstance(op, AddColumnOp):
        assert op.column is not None
        col = op.column
        if not col.nullable and col.default is None and col.computed is None:
            qt = dialect.qtable(op.table_name)
            sql = f"SELECT COUNT(*) FROM {qt}"
            pcs.append(
                Precheck(
                    description=(
                        f"cannot add NOT NULL column {op.table_name}.{col.name} without a server_default "
                        f"to a non-empty table"
                    ),
                    sql=sql,
                    sample_sql=f"SELECT * FROM {qt} LIMIT {max_sample}",
                )
            )
    elif isinstance(op, AlterColumnOp):
        assert op.old_column is not None and op.new_column is not None
        pcs.extend(_alter_prechecks(op, dialect, max_sample))
    elif isinstance(op, RebuildTableOp):
        pcs.extend(_rebuild_prechecks(op, dialect, max_sample))
    elif isinstance(op, AddUniqueOp):
        assert op.constraint is not None
        pcs.append(_unique_precheck(op.table_name, op.constraint.columns, dialect, max_sample))
    elif isinstance(op, ReplaceUniqueOp):
        assert op.new_constraint is not None
        pcs.append(_unique_precheck(op.table_name, op.new_constraint.columns, dialect, max_sample))
    elif isinstance(op, CreateIndexOp):
        assert op.index is not None
        if op.index.unique:
            pcs.append(_index_unique_precheck(op.table_name, op.index, dialect, max_sample))
    elif isinstance(op, ReplaceIndexOp):
        assert op.new_index is not None
        if op.new_index.unique:
            pcs.append(_index_unique_precheck(op.table_name, op.new_index, dialect, max_sample))
    elif isinstance(op, AddForeignKeyOp):
        assert op.fk is not None
        pcs.append(_fk_precheck(op.table_name, op.fk, dialect, max_sample))
    elif isinstance(op, ReplaceForeignKeyOp):
        assert op.new_fk is not None
        pcs.append(_fk_precheck(op.table_name, op.new_fk, dialect, max_sample))
    elif isinstance(op, AddCheckOp):
        assert op.check is not None
        pcs.append(_check_precheck(op.table_name, op.check.sqltext, dialect, max_sample))
    elif isinstance(op, ReplaceCheckOp):
        assert op.new_check is not None
        pcs.append(_check_precheck(op.table_name, op.new_check.sqltext, dialect, max_sample))

    if policy is not None and not policy.allow_expensive and _is_expensive(op, dialect):
        threshold = max(0, int(policy.max_rows_for_rewrite))
        qt = dialect.qtable(op.table_name or "")
        pcs.append(
            Precheck(
                description=(
                    f"table {op.table_name} has more than {threshold} row(s); this operation may rewrite "
                    f"the table (set allow_expensive=True / --allow-expensive to proceed)"
                ),
                sql=f"SELECT CASE WHEN COUNT(*) > {threshold} THEN COUNT(*) ELSE 0 END FROM {qt}",
                sample_sql=None,
            )
        )
    op.prechecks = pcs
    return pcs


def _is_expensive(op: Op, dialect: BaseDialect) -> bool:
    if isinstance(op, RebuildTableOp):
        return True
    if isinstance(op, AlterColumnOp):
        if "type" in op.changes:
            return True
        if dialect.name == "mysql":
            return True
    return False


def _unique_precheck(table_name: str, columns: tuple[str, ...], dialect: BaseDialect, n: int) -> Precheck:
    qt = dialect.qtable(table_name)
    qcols = [dialect.quote(c) for c in columns]
    cols_csv = ", ".join(qcols)
    not_null = " AND ".join(f"{c} IS NOT NULL" for c in qcols)
    where = f" WHERE {not_null}" if not_null else ""
    inner = f"SELECT {cols_csv} FROM {qt}{where} GROUP BY {cols_csv} HAVING COUNT(*) > 1"
    return Precheck(
        description=f"duplicate rows would violate UNIQUE ({', '.join(columns)}) on {table_name}",
        sql=f"SELECT COUNT(*) FROM ({inner}) AS _sqlmodel_sync_dups",
        sample_sql=f"{inner} LIMIT {n}",
    )


def _index_unique_precheck(table_name: str, index: IndexIR, dialect: BaseDialect, n: int) -> Precheck:
    if index.column_names is not None:
        return _unique_precheck(table_name, index.column_names, dialect, n)
    qt = dialect.qtable(table_name)
    elems = [
        dialect.render_index_element(e, is_col) for e, is_col in zip(index.elements, index.element_is_column)
    ]
    if not elems:
        return Precheck(
            description=f"cannot verify uniqueness of opaque index {index.name}",
            sql="SELECT 0",
        )
    elems_csv = ", ".join(elems)
    not_null = " AND ".join(f"({e}) IS NOT NULL" for e in elems)
    where = f" WHERE {not_null}"
    if index.where:
        where += f" AND ({index.where})"
    inner = f"SELECT {elems_csv} FROM {qt}{where} GROUP BY {elems_csv} HAVING COUNT(*) > 1"
    return Precheck(
        description=f"duplicate rows would violate unique index {index.name} on {table_name}",
        sql=f"SELECT COUNT(*) FROM ({inner}) AS _sqlmodel_sync_dups",
        sample_sql=f"SELECT * FROM {qt}{where} LIMIT {n}",
    )


def _fk_precheck(table_name: str, fk: ForeignKeyIR, dialect: BaseDialect, n: int) -> Precheck:
    child = dialect.qtable(table_name)
    parent = dialect.qtable(fk.ref_table, fk.ref_schema)
    not_null = " AND ".join(f"c.{dialect.quote(col)} IS NOT NULL" for col in fk.columns)
    join = " AND ".join(
        f"p.{dialect.quote(rcol)} = c.{dialect.quote(col)}" for col, rcol in zip(fk.columns, fk.ref_columns)
    )
    where = f"{not_null} AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE {join})"
    return Precheck(
        description=(
            f"rows in {table_name} reference missing {fk.ref_table}({', '.join(fk.ref_columns)}) rows"
        ),
        sql=f"SELECT COUNT(*) FROM {child} c WHERE {where}",
        sample_sql=f"SELECT c.* FROM {child} c WHERE {where} LIMIT {n}",
    )


def _check_precheck(table_name: str, expr: str, dialect: BaseDialect, n: int) -> Precheck:
    qt = dialect.qtable(table_name)
    where = f"({expr}) IS FALSE"
    return Precheck(
        description=f"existing rows violate CHECK ({expr}) on {table_name}",
        sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
        sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
    )


def _alter_prechecks(op: AlterColumnOp, dialect: BaseDialect, n: int) -> list[Precheck]:
    assert op.old_column is not None and op.new_column is not None
    old, new = op.old_column, op.new_column
    qt = dialect.qtable(op.table_name)
    qc = dialect.quote(new.name)
    out: list[Precheck] = []
    if "nullable_tighten" in op.changes:
        where = f"{qc} IS NULL"
        out.append(
            Precheck(
                description=f"column {op.table_name}.{new.name} contains NULL values",
                sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
                sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
            )
        )
    if "type" in op.changes and op.type_kind in ("narrow", "cast"):
        out.extend(_type_prechecks(op.table_name, old, new, op.type_kind, dialect, n))
    return out


def _type_prechecks(
    table_name: str,
    old: ColumnIR,
    new: ColumnIR,
    kind: str | None,
    dialect: BaseDialect,
    n: int,
    *,
    cast_expr: str | None = None,
) -> list[Precheck]:
    qt = dialect.qtable(table_name)
    qc = dialect.quote(new.name)
    out: list[Precheck] = []
    if kind == "cast":
        cast_expr = cast_expr or new.cast_expr
    string_families = ("string", "text")
    if old.type.family in string_families and new.type.family in string_families and new.type.length is not None:
        is_mysql = dialect.name in ("mysql", "mariadb")
        length_fn = "CHAR_LENGTH" if is_mysql else "LENGTH"
        text_cast = "CHAR" if is_mysql else "TEXT"
        where = f"{qc} IS NOT NULL AND {length_fn}(CAST({qc} AS {text_cast})) > {new.type.length}"
        out.append(
            Precheck(
                description=f"values in {table_name}.{new.name} exceed length {new.type.length}",
                sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
                sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
            )
        )
    if old.type.family == "integer" and new.type.family == "integer" and new.type.size is not None:
        unsigned = new.type.rendered.endswith(" UNSIGNED")
        bounds = {8: 127, 16: 32767, 24: 8388607, 32: 2147483647, 64: 9223372036854775807}
        hi = bounds.get(new.type.size)
        lo = 0 if unsigned else -(hi + 1 if hi is not None else 0)
        if hi is not None:
            where = f"{qc} IS NOT NULL AND ({qc} < {lo} OR {qc} > {hi})"
            out.append(
                Precheck(
                    description=f"values in {table_name}.{new.name} exceed the target integer range",
                    sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
                    sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
                )
            )

    if new.type.family == "numeric" and new.type.precision is not None:
        scale = new.type.scale or 0
        int_digits = new.type.precision - scale
        limit = 10 ** int_digits
        where = f"{qc} IS NOT NULL AND (ABS({qc}) >= {limit} OR ROUND({qc}, {scale}) <> {qc})"
        out.append(
            Precheck(
                description=(
                    f"values in {table_name}.{new.name} exceed NUMERIC({new.type.precision}, {scale})"
                ),
                sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
                sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
            )
        )

    # Family-specific checks above already prove losslessness for same-family
    # narrowing (string length, integer range, numeric precision/scale).
    covered_by_family_check = (
        (new.type.family in string_families and new.type.length is not None)
        or (old.type.family == "integer" and new.type.family == "integer" and new.type.size is not None)
        or (new.type.family == "numeric" and new.type.precision is not None)
    )
    if kind == "narrow" and covered_by_family_check:
        return out

    # Cast + round-trip validation for every other narrow/cast change.
    old_cast_type = _cast_type(old.type, dialect)
    new_cast_type = _cast_type(new.type, dialect)
    if cast_expr:
        converted = f"({cast_expr})"
    else:
        converted = f"CAST({qc} AS {new_cast_type})"
    if dialect.name in ("mysql", "mariadb"):
        # Compare byte representations: CAST(... AS CHAR) uses the connection
        # collation which may differ from the column collation.
        roundtrip = f"CAST(CAST({converted} AS CHAR) AS BINARY) <> CAST({qc} AS BINARY)"
    else:
        roundtrip = f"CAST({converted} AS {old_cast_type}) <> {qc}"
    where = f"{qc} IS NOT NULL AND ({converted} IS NULL OR {roundtrip})"
    out.append(
        Precheck(
            description=f"type conversion of {table_name}.{new.name} to {new.type.rendered} is not lossless",
            sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
            sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
        )
    )
    return out


def _rebuild_prechecks(op: RebuildTableOp, dialect: BaseDialect, n: int) -> list[Precheck]:
    assert op.desired_table is not None and op.actual_table is not None
    desired, actual = op.desired_table, op.actual_table
    table_name = op.table_name
    qt = dialect.qtable(table_name)
    actual_cols = {c.name: c for c in actual.columns}
    pcs: list[Precheck] = []

    for dcol in desired.columns:
        acol = actual_cols.get(dcol.name)
        if acol is None:
            if not dcol.nullable and dcol.computed is None and dcol.default is None:
                pcs.append(
                    Precheck(
                        description=(
                            f"cannot add NOT NULL column {table_name}.{dcol.name} without a server_default "
                            f"to a non-empty table"
                        ),
                        sql=f"SELECT COUNT(*) FROM {qt}",
                        sample_sql=f"SELECT * FROM {qt} LIMIT {n}",
                    )
                )
            continue
        if not dcol.nullable and acol.nullable and dcol.computed is None:
            qc = dialect.quote(dcol.name)
            where = f"{qc} IS NULL"
            pcs.append(
                Precheck(
                    description=f"column {table_name}.{dcol.name} contains NULL values",
                    sql=f"SELECT COUNT(*) FROM {qt} WHERE {where}",
                    sample_sql=f"SELECT * FROM {qt} WHERE {where} LIMIT {n}",
                )
            )
        cmp = compare_types(acol.type, dcol.type)
        if cmp in ("narrow", "cast"):
            pcs.extend(_type_prechecks(table_name, acol, dcol, cmp, dialect, n))

    actual_uq_sigs = {u.signature() for u in actual.unique_constraints}
    actual_unique_index_sigs = {
        tuple(sorted(i.column_names))
        for i in actual.indexes
        if i.unique and i.column_names is not None and i.where is None and i.using is None
    }
    for uq in desired.unique_constraints:
        if uq.signature() not in actual_uq_sigs and uq.signature() not in actual_unique_index_sigs:
            pcs.append(_unique_precheck(table_name, uq.columns, dialect, n))

    actual_fk_sigs = {f.signature() for f in actual.foreign_keys}
    for fk in desired.foreign_keys:
        if fk.signature() not in actual_fk_sigs:
            pcs.append(_fk_precheck(table_name, fk, dialect, n))

    actual_ck_sigs = {c.signature() for c in actual.check_constraints}
    for ck in desired.check_constraints:
        if ck.signature() not in actual_ck_sigs:
            pcs.append(_check_precheck(table_name, ck.sqltext, dialect, n))

    actual_idx_sigs = {i.signature() for i in actual.indexes if not i.opaque}
    actual_uq_sigs2 = {u.signature() for u in actual.unique_constraints}
    for idx in desired.indexes:
        if idx.unique and not idx.opaque:
            if idx.signature() not in actual_idx_sigs:
                if idx.column_names is not None and tuple(sorted(idx.column_names)) in actual_uq_sigs2:
                    continue
                pcs.append(_index_unique_precheck(table_name, idx, dialect, n))
    return pcs


def run_prechecks(conn: Connection, op: Op, dialect: BaseDialect) -> bool:
    """Run all prechecks for *op*; mark it blocked and return False on failure."""
    for pc in op.prechecks:
        try:
            count = conn.execute(text(pc.sql)).scalar()
            count = int(count or 0)
        except Exception as exc:  # cast errors etc. mean "not provably safe"
            op.status = "blocked"
            op.block_reason = f"{pc.description}: {exc}"
            return False
        if count > 0:
            op.status = "blocked"
            op.block_reason = f"{pc.description} ({count} offending row(s))"
            if pc.sample_sql:
                try:
                    rows = conn.execute(text(pc.sample_sql)).fetchmany(3)
                    op.block_sample = "; ".join(str(tuple(r)) for r in rows)
                except Exception:
                    op.block_sample = None
            return False
    return True


def _cast_type(t, dialect: BaseDialect) -> str:
    """Target type name legal in the dialect's CAST(... AS ...) syntax."""
    if dialect.name in ("mysql", "mariadb"):
        if t.family == "integer":
            return "UNSIGNED" if t.rendered.endswith(" UNSIGNED") else "SIGNED"
        if t.family == "json":
            return "JSON"
        if t.family in ("string", "text", "enum"):
            return "CHAR"
        if t.family == "numeric":
            if t.precision is not None:
                return f"DECIMAL({t.precision},{t.scale or 0})"
            return "DECIMAL(65,30)"
        if t.family == "float":
            return "DOUBLE"
        if t.family == "datetime":
            return "DATETIME"
        if t.family == "date":
            return "DATE"
        if t.family == "time":
            return "TIME"
        if t.family == "binary":
            return "BINARY"
        return "CHAR"
    if t.family == "enum" and t.enum_name:
        return dialect.quote(t.enum_name)
    return t.rendered
