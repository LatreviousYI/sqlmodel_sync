"""SQLite DDL dialect (with optional transactional table rebuild)."""

from __future__ import annotations

import hashlib

from ..errors import UnsupportedChangeError
from ..ir import ColumnIR, ForeignKeyIR, IndexIR, TableIR, UniqueConstraintIR
from ..ops import RebuildTableOp
from ..types import compare_types
from .base import BaseDialect, RebuildPlan


class SQLiteDialect(BaseDialect):
    name = "sqlite"
    max_identifier_len = 256
    supports_comments = False
    inline_primary_key = True

    def column_sql(
        self,
        col: ColumnIR,
        *,
        for_create: bool = True,
        inline_pk: bool = False,
        serial: bool = False,
    ) -> str:
        parts = [self.quote(col.name), self.render_type(col)]
        if col.computed is not None:
            parts.append(f"GENERATED ALWAYS AS ({col.computed}) STORED")
        if inline_pk:
            parts.append("PRIMARY KEY")
        elif not col.nullable:
            parts.append("NOT NULL")
        if col.default is not None and col.computed is None:
            parts.append(f"DEFAULT {col.default}")
        return " ".join(parts)

    def alter_column_statements(
        self,
        table_name: str,
        old_col: ColumnIR,
        new_col: ColumnIR,
        changes: tuple[str, ...],
        *,
        type_kind: str | None = None,
        cast_expr: str | None = None,
        table_schema: str | None = None,
    ) -> list[str]:
        raise UnsupportedChangeError("SQLite cannot ALTER COLUMN; enable sqlite_rebuild_tables")

    def drop_index_sql(self, table_name: str, index_name: str) -> str:
        return f"DROP INDEX {self.quote(index_name)}"

    def add_unique_sql(self, table_name: str, uc: UniqueConstraintIR, *, name_override=None, table_is_new=False) -> str:
        raise UnsupportedChangeError("SQLite cannot ADD CONSTRAINT; enable sqlite_rebuild_tables")

    def drop_unique_sql(self, table_name: str, uc: UniqueConstraintIR) -> str:
        raise UnsupportedChangeError("SQLite cannot DROP CONSTRAINT; enable sqlite_rebuild_tables")

    def add_fk_sql(self, table_name: str, fk: ForeignKeyIR, *, not_valid: bool = False, name_override=None) -> str:
        raise UnsupportedChangeError("SQLite cannot ADD CONSTRAINT; enable sqlite_rebuild_tables")

    def drop_fk_sql(self, table_name: str, fk: ForeignKeyIR) -> str:
        raise UnsupportedChangeError("SQLite cannot DROP CONSTRAINT; enable sqlite_rebuild_tables")

    def add_check_sql(self, table_name: str, ck, *, not_valid: bool = False, name_override=None) -> str:
        raise UnsupportedChangeError("SQLite cannot ADD CONSTRAINT; enable sqlite_rebuild_tables")

    def drop_check_sql(self, table_name: str, ck) -> str:
        raise UnsupportedChangeError("SQLite cannot DROP CONSTRAINT; enable sqlite_rebuild_tables")

    # ------------------------------------------------------------- rebuild
    def rebuild_plan(self, op: RebuildTableOp) -> RebuildPlan:
        assert op.desired_table is not None and op.actual_table is not None
        desired = op.desired_table
        actual = op.actual_table
        table_name = op.table_name
        temp_name = self._temp_name(table_name)

        # Preserve columns that exist in the database but not in the model:
        # the library never drops data.
        desired_col_names = set(desired.column_names)
        extra_cols = [c for c in actual.columns if c.name not in desired_col_names]
        columns = (*desired.columns, *extra_cols)

        desired_uq_sigs = {u.signature() for u in desired.unique_constraints}
        desired_uq_names = {u.name for u in desired.unique_constraints if u.name}
        extra_uqs = [
            u for u in actual.unique_constraints
            if u.signature() not in desired_uq_sigs and not (u.name and u.name in desired_uq_names)
        ]

        desired_fk_sigs = {f.signature() for f in desired.foreign_keys}
        desired_fk_names = {f.name for f in desired.foreign_keys if f.name}
        extra_fks = [
            f for f in actual.foreign_keys
            if f.signature() not in desired_fk_sigs and not (f.name and f.name in desired_fk_names)
        ]

        desired_ck_sigs = {c.signature() for c in desired.check_constraints}
        desired_ck_names = {c.name for c in desired.check_constraints if c.name}
        extra_cks = [
            c for c in actual.check_constraints
            if c.signature() not in desired_ck_sigs and not (c.name and c.name in desired_ck_names)
        ]

        desired_idx_sigs = {i.signature() for i in desired.indexes if not i.opaque}
        desired_idx_names = {i.name for i in desired.indexes if i.name}
        extra_idxs = [
            i for i in actual.indexes
            if i.signature() not in desired_idx_sigs and not (i.name and i.name in desired_idx_names)
        ]

        if op.drop_extra_constraints:
            extra_uqs, extra_fks, extra_cks = [], [], []
        combined = TableIR(
            name=table_name,
            columns=tuple(columns),
            primary_key=actual.primary_key if actual.primary_key != desired.primary_key else desired.primary_key,
            indexes=tuple([*desired.indexes, *extra_idxs]),
            unique_constraints=tuple([*desired.unique_constraints, *extra_uqs]),
            foreign_keys=tuple([*desired.foreign_keys, *extra_fks]),
            check_constraints=tuple([*desired.check_constraints, *extra_cks]),
            comment=None,
            schema=desired.schema,
        )

        create_sql = self.create_table_statements(combined, name=temp_name)[0]
        copy_cols = [c.name for c in actual.columns if c.name in set(combined.column_names)]
        qcols = ", ".join(self.quote(c) for c in copy_cols)
        desired_by_name = {c.name: c for c in desired.columns}
        actual_by_name = {c.name: c for c in actual.columns}
        select_exprs: list[str] = []
        for cname in copy_cols:
            dcol = desired_by_name.get(cname)
            acol = actual_by_name.get(cname)
            if dcol is not None and acol is not None and dcol.cast_expr and compare_types(acol.type, dcol.type) != "equal":
                select_exprs.append(f"({dcol.cast_expr})")
            else:
                select_exprs.append(self.quote(cname))
        copy_sql = (
            f"INSERT INTO {self.qtable(temp_name)} ({qcols}) "
            f"SELECT {', '.join(select_exprs)} FROM {self.qtable(table_name)}"
        )
        count_old = f"SELECT COUNT(*) FROM {self.qtable(table_name)}"
        count_new = f"SELECT COUNT(*) FROM {self.qtable(temp_name)}"
        drop_old = f"DROP TABLE {self.qtable(table_name)}"
        rename = f"ALTER TABLE {self.qtable(temp_name)} RENAME TO {self.quote(table_name)}"

        post: list[str] = []
        for idx in combined.indexes:
            if idx.opaque and idx.raw_sql:
                post.append(idx.raw_sql)
            else:
                try:
                    post.append(self.create_index_sql(idx, table_name))
                except UnsupportedChangeError:
                    pass

        return RebuildPlan(
            temp_name=temp_name,
            combined_table=combined,
            pre_statements=[create_sql],
            copy_sql=copy_sql,
            count_old_sql=count_old,
            count_new_sql=count_new,
            drop_old_sql=drop_old,
            rename_sql=rename,
            post_statements=post,
        )

    @staticmethod
    def _temp_name(table_name: str) -> str:
        base = f"__sqlmodel_sync_new_{table_name}"
        if len(base) <= 60:
            return base
        digest = hashlib.sha1(table_name.encode()).hexdigest()[:8]
        return base[:51] + "_" + digest
