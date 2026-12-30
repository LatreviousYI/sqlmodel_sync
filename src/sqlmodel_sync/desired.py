"""Extract the desired SchemaIR from a SQLModel / SQLAlchemy MetaData."""

from __future__ import annotations

import logging
from typing import Any, Iterable

from sqlalchemy import CheckConstraint, Column, MetaData, PrimaryKeyConstraint, Table, UniqueConstraint, types as sa_types
from sqlalchemy.engine import Dialect
from sqlalchemy.sql.elements import ClauseElement, ColumnClause, TextClause
from sqlalchemy.sql.visitors import replacement_traverse

from .ir import (
    CheckConstraintIR,
    ColumnIR,
    EnumIR,
    ForeignKeyIR,
    IndexIR,
    SchemaIR,
    TableIR,
    UniqueConstraintIR,
    normalise_fk_action,
)
from .types import normalise_default, normalise_typed_default, type_info

logger = logging.getLogger("sqlmodel_sync")


def from_metadata(
    metadata: MetaData,
    dialect: Dialect,
    *,
    include: Iterable[str] | None = None,
    exclude: Iterable[str] = (),
) -> SchemaIR:
    include_set = set(include) if include is not None else None
    exclude_set = set(exclude)

    tables: dict[str, TableIR] = {}
    enums: dict[str, EnumIR] = {}

    for key in sorted(metadata.tables):
        table = metadata.tables[key]
        if include_set is not None and table.name not in include_set:
            continue
        if table.name in exclude_set:
            continue
        table_ir = _table_ir(table, dialect)
        tables[table_ir.name] = table_ir
        if dialect.name == "postgresql":
            for col in table.columns:
                typ = col.type
                if isinstance(typ, sa_types.Enum) and getattr(typ, "name", None):
                    enum_schema = getattr(typ, "schema", None) or table.schema
                    enums.setdefault(
                        typ.name,
                        EnumIR(
                            name=typ.name,
                            values=tuple(str(v) for v in (typ.enums or ())),
                            schema=enum_schema,
                        ),
                    )

    return SchemaIR(tables=tables, enums=enums)


def _sync_info(obj: Any) -> dict:
    info = getattr(obj, "info", None) or {}
    sync = info.get("sync")
    if isinstance(sync, dict):
        return sync
    return info if isinstance(info, dict) else {}


def _table_ir(table: Table, dialect: Dialect) -> TableIR:
    supports_comments = dialect.name != "sqlite"
    pk_columns = tuple(c.name for c in table.primary_key.columns)
    single_int_pk = (
        len(pk_columns) == 1
        and pk_columns[0] in table.columns
        and table.columns[pk_columns[0]].type is not None
    )

    columns: list[ColumnIR] = []
    for col in table.columns:
        columns.append(_column_ir(col, dialect, pk_columns, single_int_pk, supports_comments))

    indexes = tuple(sorted((_index_ir(idx, table, dialect) for idx in table.indexes), key=lambda i: i.name or ""))
    uqs: list[UniqueConstraintIR] = []
    checks: list[CheckConstraintIR] = []
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint) and not isinstance(constraint, PrimaryKeyConstraint):
            cols = tuple(c.name for c in constraint.columns)
            uqs.append(
                UniqueConstraintIR(
                    name=constraint.name,
                    columns=cols,
                    explicit_name=bool(constraint.name),
                )
            )
        elif isinstance(constraint, CheckConstraint):
            sqltext = _compile_sql(constraint.sqltext, dialect)
            checks.append(
                CheckConstraintIR(
                    name=constraint.name,
                    sqltext=sqltext,
                    explicit_name=bool(constraint.name),
                )
            )

    fks: list[ForeignKeyIR] = []
    for fk in table.foreign_key_constraints:
        fks.append(_fk_ir(fk, dialect.name))

    table_info = _sync_info(table)
    return TableIR(
        name=table.name,
        columns=tuple(columns),
        primary_key=pk_columns,
        indexes=indexes,
        unique_constraints=tuple(uqs),
        foreign_keys=tuple(sorted(fks, key=lambda f: (f.name or "", f.columns, f.ref_table))),
        check_constraints=tuple(sorted(checks, key=lambda c: (c.name or "", c.sqltext))),
        comment=table.comment if supports_comments else None,
        schema=table.schema,
        renamed_from=table_info.get("renamed_from"),
        raw=table,
    )


def _column_ir(
    col: Column,
    dialect: Dialect,
    pk_columns: tuple[str, ...],
    single_pk_table: bool,
    supports_comments: bool,
) -> ColumnIR:
    is_pk = col.name in pk_columns
    tinfo = type_info(col.type, dialect)

    default_sql: str | None = None
    if col.server_default is not None and col.computed is None:
        try:
            compiler = dialect.ddl_compiler(dialect, None)
            default_sql = compiler.get_column_default_string(col)
        except Exception:  # pragma: no cover - defensive
            default_sql = str(col.server_default.arg)
        default_sql = normalise_default(default_sql, dialect.name)
        default_sql = normalise_typed_default(default_sql, tinfo, dialect.name)

    auto = False
    if getattr(col, "identity", None) is not None:
        auto = True
    elif col.autoincrement is True:
        auto = True
    elif col.autoincrement == "auto" and is_pk and single_pk_table and tinfo.family == "integer":
        auto = True

    computed = None
    if col.computed is not None:
        computed = _compile_sql(col.computed.sqltext, dialect)

    info = _sync_info(col)
    renamed_from = info.get("renamed_from")
    cast_expr = info.get("cast")

    return ColumnIR(
        name=col.name,
        type=tinfo,
        nullable=False if is_pk else bool(col.nullable),
        default=default_sql,
        comment=col.comment if supports_comments else None,
        primary_key=is_pk,
        autoincrement=auto,
        identity=getattr(col, "identity", None) is not None,
        computed=computed,
        renamed_from=renamed_from,
        cast_expr=cast_expr,
        raw=col,
    )


def _index_ir(idx: Any, table: Table, dialect: Dialect) -> IndexIR:
    elements: list[str] = []
    is_cols: list[bool] = []
    for expr in idx.expressions:
        if isinstance(expr, Column):
            elements.append(expr.name)
            is_cols.append(True)
        else:
            elements.append(_compile_index_expr(expr, dialect))
            is_cols.append(False)

    opts = _dialect_opts(idx, dialect.name)
    where_raw = opts.get("where")
    if where_raw is None or where_raw is False or (isinstance(where_raw, str) and not where_raw.strip()):
        where = None
    else:
        where = _compile_index_expr(where_raw, dialect)
    using = opts.get("using")
    using = str(using).lower() if using not in (None, False, "") else None
    include_raw = opts.get("include") or ()
    include = tuple(c.name if isinstance(c, Column) else str(c) for c in include_raw) if include_raw else ()

    return IndexIR(
        name=idx.name,
        elements=tuple(elements),
        element_is_column=tuple(is_cols),
        unique=bool(idx.unique),
        where=where,
        using=using,
        include=include,
        explicit_name=bool(idx.name),
        ignore_sort=dialect.name in ("mysql", "mariadb", "sqlite"),
    )


def _fk_ir(fk: Any, dialect_name: str = "postgresql") -> ForeignKeyIR:
    elements = list(fk.elements)
    columns = tuple(el.parent.name for el in elements)
    ref_columns: list[str] = []
    ref_table: str | None = None
    ref_schema: str | None = None
    for el in elements:
        try:
            target = el.column
            ref_columns.append(target.name)
            ref_table = target.table.name
            ref_schema = target.table.schema
        except Exception:
            parts = str(el.target_fullname).split(".")
            ref_columns.append(parts[-1])
            ref_table = parts[-2] if len(parts) >= 2 else ""
            ref_schema = parts[0] if len(parts) > 2 else None
    assert ref_table is not None
    return ForeignKeyIR(
        name=fk.name,
        columns=columns,
        ref_table=ref_table,
        ref_columns=tuple(ref_columns),
        ref_schema=ref_schema,
        ondelete=normalise_fk_action(fk.ondelete),
        onupdate=normalise_fk_action(fk.onupdate),
        deferrable=fk.deferrable if dialect_name == "postgresql" else None,
        initially=(fk.initially.upper() if isinstance(fk.initially, str) else fk.initially)
        if dialect_name == "postgresql" else None,
        match=(fk.match.upper() if isinstance(fk.match, str) else fk.match)
        if dialect_name == "postgresql" else None,
        explicit_name=bool(fk.name),
    )


def _dialect_opts(obj: Any, dialect_name: str) -> dict:
    try:
        opts = obj.dialect_options
        if hasattr(opts, "get"):
            value = opts.get(dialect_name, {})
            if value:
                return dict(value)
        try:
            return dict(opts[dialect_name])
        except Exception:
            return {}
    except Exception:  # pragma: no cover - defensive
        return {}


def _compile_sql(value: Any, dialect: Dialect) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return str(value.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
    except Exception:
        try:
            return str(value.compile(dialect=dialect))
        except Exception:
            return str(value)



def _compile_index_expr(expr: Any, dialect: Dialect) -> str:
    """Compile an index expression without table qualifiers.

    ``CREATE INDEX ... ON t (lower(t.name))`` is rejected by some databases;
    index expressions must reference bare column names.  SQLAlchemy's normal
    expression compiler emits table-qualified columns, so bound columns are
    replaced with unbound ``ColumnClause`` objects before compiling.
    """
    if isinstance(expr, TextClause):
        return str(expr.text)
    def _replace(elem: Any) -> Any:
        if isinstance(elem, Column):
            return ColumnClause(elem.name, type_=elem.type)
        return None
    try:
        rewritten = replacement_traverse(expr, {}, _replace)
        return str(rewritten.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
    except Exception:
        return _compile_sql(expr, dialect)
