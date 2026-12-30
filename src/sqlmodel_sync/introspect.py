"""Reflect the actual database schema into the normalised IR."""

from __future__ import annotations

import json
import warnings
from typing import Any, Iterable

from sqlalchemy import inspect, text as sql_text, types as sa_types
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.exc import SAWarning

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


def from_database(
    conn: Connection,
    dialect: Dialect,
    *,
    include: Iterable[str] | None = None,
    exclude: Iterable[str] = (),
    schema: str | None = None,
) -> SchemaIR:
    include_set = set(include) if include is not None else None
    exclude_set = set(exclude)
    inspector = inspect(conn)

    names = sorted(inspector.get_table_names(schema=schema))
    tables: dict[str, TableIR] = {}
    enums: dict[str, EnumIR] = {}

    for name in names:
        if include_set is not None and name not in include_set:
            continue
        if name in exclude_set:
            continue
        tables[name] = _table_ir(conn, inspector, name, dialect, schema, enums)

    if dialect.name == "postgresql":
        try:
            for item in inspector.get_enums(schema=schema):
                ename = item.get("name")
                if not ename:
                    continue
                labels = tuple(str(v) for v in (item.get("labels") or ()))
                enums[ename] = EnumIR(name=ename, values=labels, schema=item.get("schema", schema))
        except (NotImplementedError, AttributeError):
            pass

    return SchemaIR(tables=tables, enums=enums)


def _table_ir(
    conn: Connection,
    inspector: Any,
    name: str,
    dialect: Dialect,
    schema: str | None,
    enums: dict[str, EnumIR],
) -> TableIR:
    supports_comments = dialect.name != "sqlite"
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*expression-based index.*", category=SAWarning)
        raw_columns = inspector.get_columns(name, schema=schema)
        pk_info = inspector.get_pk_constraint(name, schema=schema) or {}
        raw_indexes = inspector.get_indexes(name, schema=schema)
        raw_uniques = inspector.get_unique_constraints(name, schema=schema)
        raw_fks = inspector.get_foreign_keys(name, schema=schema)
        raw_checks = inspector.get_check_constraints(name, schema=schema)

    pk_columns = tuple(pk_info.get("constrained_columns") or ())
    pk_name = pk_info.get("name")

    # SQLAlchemy's MySQL reflection currently drops BIT column defaults (it
    # returns None even though information_schema.COLUMNS.COLUMN_DEFAULT has
    # e.g. "b'0'").  Fetch raw defaults as a fallback for those columns.
    mysql_bit_defaults: dict[str, str] = {}
    if dialect.name in ("mysql", "mariadb"):
        try:
            rows = conn.execute(
                sql_text(
                    "SELECT COLUMN_NAME, COLUMN_DEFAULT FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = COALESCE(:schema, DATABASE()) AND TABLE_NAME = :table"
                ),
                {"schema": schema, "table": name},
            ).mappings().all()
            for row in rows:
                cname = row["COLUMN_NAME"]
                raw_col = next((c for c in raw_columns if c["name"] == cname), None)
                if (
                    row["COLUMN_DEFAULT"] is not None
                    and raw_col is not None
                    and raw_col.get("default") is None
                    and type_info(raw_col["type"], dialect).family == "bit"
                ):
                    mysql_bit_defaults[cname] = str(row["COLUMN_DEFAULT"])
        except Exception:
            mysql_bit_defaults = {}

    columns: list[ColumnIR] = []
    for col in raw_columns:
        cname = col["name"]
        is_pk = cname in pk_columns
        tinfo = type_info(col["type"], dialect)
        raw_default = col.get("default")
        if raw_default is None and cname in mysql_bit_defaults:
            raw_default = mysql_bit_defaults[cname]
        default_sql = normalise_default(raw_default, dialect.name)
        if is_pk and default_sql and default_sql.startswith("nextval("):
            # PostgreSQL serial / identity sequence default is implementation detail.
            default_sql = None
        default_sql = normalise_typed_default(default_sql, tinfo, dialect.name)
        identity = col.get("identity")
        auto = bool(col.get("autoincrement") is True or identity or (is_pk and default_sql is None and tinfo.family == "integer"))
        computed = col.get("computed")
        computed_sql = None
        if computed:
            computed_sql = str(computed.get("sqltext", computed)) if isinstance(computed, dict) else str(computed)
        columns.append(
            ColumnIR(
                name=cname,
                type=tinfo,
                nullable=False if is_pk else bool(col.get("nullable", True)),
                default=default_sql,
                comment=col.get("comment") if supports_comments else None,
                primary_key=is_pk,
                autoincrement=auto,
                identity=identity is not None,
                computed=computed_sql,
            )
        )

        if dialect.name == "postgresql" and isinstance(col["type"], sa_types.Enum) and getattr(col["type"], "name", None):
            ename = col["type"].name
            enums.setdefault(
                ename,
                EnumIR(name=ename, values=tuple(str(v) for v in (col["type"].enums or ())), schema=col["type"].schema or schema),
            )

    uqs: list[UniqueConstraintIR] = []
    for uq in raw_uniques:
        cols = tuple(c for c in (uq.get("column_names") or ()) if c)
        if not cols:
            continue
        uqs.append(UniqueConstraintIR(name=uq.get("name"), columns=cols, explicit_name=bool(uq.get("name"))))

    unique_names = {u.name for u in uqs if u.name}
    if pk_name:
        unique_names.add(pk_name)
    for idx in raw_indexes:
        if idx.get("duplicates_constraint"):
            unique_names.add(idx.get("name"))

    indexes: list[IndexIR] = []
    seen_index_names: set[str] = set()
    for idx in raw_indexes:
        iname = idx.get("name")
        if iname and iname.startswith("sqlite_autoindex_"):
            continue
        if iname and iname in unique_names and iname != pk_name:
            # Backing index of a unique constraint / duplicate reflection.
            continue
        indexes.append(_index_ir(idx, dialect))
        if iname:
            seen_index_names.add(iname)

    if dialect.name == "sqlite":
        for extra in _sqlite_extra_indexes(conn, name, seen_index_names):
            indexes.append(extra)

    fks: list[ForeignKeyIR] = []
    for fk in raw_fks:
        options = fk.get("options") or {}
        fks.append(
            ForeignKeyIR(
                name=fk.get("name"),
                columns=tuple(fk.get("constrained_columns") or ()),
                ref_table=fk.get("referred_table") or "",
                ref_columns=tuple(fk.get("referred_columns") or ()),
                ref_schema=fk.get("referred_schema"),
                ondelete=normalise_fk_action(options.get("ondelete")),
                onupdate=normalise_fk_action(options.get("onupdate")),
                deferrable=options.get("deferrable"),
                initially=(options.get("initially") or None),
                match=(options.get("match") or None),
                explicit_name=bool(fk.get("name")),
            )
        )

    checks: list[CheckConstraintIR] = []
    for ck in raw_checks:
        sqltext = ck.get("sqltext")
        if not sqltext:
            continue
        checks.append(
            CheckConstraintIR(
                name=ck.get("name"),
                sqltext=str(sqltext),
                explicit_name=bool(ck.get("name")),
            )
        )

    comment = None
    if supports_comments:
        try:
            comment = (inspector.get_table_comment(name, schema=schema) or {}).get("text")
        except (NotImplementedError, AttributeError):
            comment = None

    return TableIR(
        name=name,
        columns=tuple(columns),
        primary_key=pk_columns,
        indexes=tuple(sorted(indexes, key=lambda i: i.name or "")),
        unique_constraints=tuple(sorted(uqs, key=lambda u: (u.name or "", u.columns))),
        foreign_keys=tuple(sorted(fks, key=lambda f: (f.name or "", f.columns, f.ref_table))),
        check_constraints=tuple(sorted(checks, key=lambda c: (c.name or "", c.sqltext))),
        comment=comment,
        schema=schema,
    )


def _index_ir(idx: dict, dialect: Dialect) -> IndexIR:
    elements: list[str] = []
    is_cols: list[bool] = []
    col_names = list(idx.get("column_names") or [])
    expressions = list(idx.get("expressions") or [])
    sorting = idx.get("column_sorting") or {}

    def _direction(key) -> str | None:
        value = sorting.get(key)
        if value is None:
            value = sorting.get(str(key))
        if isinstance(value, (tuple, list)):
            return str(value[0]).lower() if value else None
        if isinstance(value, str):
            return value.lower()
        return None

    for cname in col_names:
        if cname is not None:
            if _direction(cname) == "desc":
                # PostgreSQL reports descending column order separately from
                # column_names; represent it the same way as a model .desc().
                elements.append(f"{cname} DESC")
                is_cols.append(False)
            else:
                elements.append(str(cname))
                is_cols.append(True)
        elif expressions:
            expr = expressions.pop(0)
            expr_text = _compile_sql(expr, dialect)
            if _direction(expr_text) == "desc" or _direction(expr) == "desc":
                expr_text = f"{expr_text} DESC"
            elements.append(expr_text)
            is_cols.append(False)
    for expr in expressions:
        expr_text = _compile_sql(expr, dialect)
        if _direction(expr_text) == "desc" or _direction(expr) == "desc":
            expr_text = f"{expr_text} DESC"
        elements.append(expr_text)
        is_cols.append(False)

    where = None
    using = None
    include: tuple[str, ...] = ()
    opts = idx.get("dialect_options") or {}
    for key, value in opts.items():
        if value is None:
            continue
        lk = str(key).lower()
        if lk == "where" or lk.endswith("_where"):
            where = _compile_sql(value, dialect)
        elif lk == "using" or lk.endswith("_using"):
            using = str(value).lower()
        elif lk == "include" or lk.endswith("_include"):
            include = tuple(str(c) for c in value)
    if include == () and idx.get("include_columns"):
        include = tuple(str(c) for c in idx.get("include_columns") or ())

    return IndexIR(
        name=idx.get("name"),
        elements=tuple(elements),
        element_is_column=tuple(is_cols),
        unique=bool(idx.get("unique")),
        where=where,
        using=using,
        include=include,
        explicit_name=bool(idx.get("name")),
        ignore_sort=dialect.name in ("mysql", "mariadb", "sqlite"),
    )


def _sqlite_extra_indexes(conn: Connection, table: str, known: set[str]) -> list[IndexIR]:
    """Detect indexes SQLAlchemy's SQLite reflection skipped (expressions)."""
    from sqlalchemy import text as sql_text

    rows = conn.execute(
        sql_text("SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name=:t AND sql IS NOT NULL"),
        {"t": table},
    ).all()
    extra: list[IndexIR] = []
    for iname, sql in rows:
        if iname in known or iname.startswith("sqlite_autoindex_"):
            continue
        extra.append(
            IndexIR(
                name=iname,
                elements=(),
                element_is_column=(),
                unique=bool(sql and "UNIQUE" in sql.upper()),
                opaque=True,
                raw_sql=str(sql),
                explicit_name=True,
            )
        )
    return extra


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
