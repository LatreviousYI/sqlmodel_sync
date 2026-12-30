"""MySQL / MariaDB DDL dialect."""

from __future__ import annotations

import re

from ..errors import UnsupportedChangeError
from ..ir import ColumnIR, EnumIR, ForeignKeyIR, IndexIR, TableIR
from .base import BaseDialect, quote_literal


class MySQLDialect(BaseDialect):
    name = "mysql"
    max_identifier_len = 64
    supports_comments = True
    inline_primary_key = False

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
        if not col.nullable:
            parts.append("NOT NULL")
        if col.default is not None and col.computed is None:
            parts.append(f"DEFAULT {self._render_default(col.default)}")
        if col.autoincrement and col.computed is None:
            parts.append("AUTO_INCREMENT")
        if col.comment is not None:
            parts.append(f"COMMENT {quote_literal(col.comment)}")
        return " ".join(parts)


    def _render_default(self, default: str) -> str:
        """Render a server default expression for MySQL DDL.

        MySQL requires parentheses around non-literal expression defaults
        (e.g. ``(uuid())``, ``(1 + 2)``).  Our comparison normaliser strips
        outer parentheses, so restore them here when needed.
        """
        s = str(default).strip()
        low = s.lower()
        if not s:
            return s
        if re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?", low):
            return s
        if (s.startswith("'") and s.endswith("'")) or low in ("null", "true", "false"):
            return s
        if re.fullmatch(r"[bB]'[01]+'", s):
            return s
        if re.match(
            r"^(?:current_(?:timestamp|date|time)|utc_(?:timestamp|date|time)|now\s*\(|localtime)",
            low,
        ):
            return s
        if low.startswith("(") and low.endswith(")"):
            return s
        return f"({s})"

    def _table_suffix(self, table: TableIR) -> str:
        if table.comment is not None:
            return f" COMMENT={quote_literal(table.comment)}"
        return ""

    def _fk_actions(self, fk: ForeignKeyIR) -> str:
        bits: list[str] = []
        if fk.ondelete:
            bits.append(f"ON DELETE {fk.ondelete}")
        if fk.onupdate:
            bits.append(f"ON UPDATE {fk.onupdate}")
        return (" " + " ".join(bits)) if bits else ""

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
        # MySQL MODIFY COLUMN requires the complete desired definition: omitting
        # an attribute silently resets it.
        return [
            f"ALTER TABLE {self.qtable(table_name, table_schema)} "
            f"MODIFY COLUMN {self.column_sql(new_col, for_create=False)}"
        ]

    def create_index_sql(
        self,
        index: IndexIR,
        table_name: str,
        *,
        concurrently: bool = False,
        name_override: str | None = None,
    ) -> str:
        if index.where:
            raise UnsupportedChangeError("MySQL does not support partial indexes")
        name = name_override or index.name or self.auto_index_name(table_name, index)
        elems = ", ".join(
            self.render_index_element(e, is_col) for e, is_col in zip(index.elements, index.element_is_column)
        )
        unique = "UNIQUE " if index.unique else ""
        using = f" USING {index.using}" if index.using else ""
        return f"CREATE {unique}INDEX {self.quote(name)}{using} ON {self.qtable(table_name)} ({elems})"

    def drop_index_sql(self, table_name: str, index_name: str) -> str:
        return f"DROP INDEX {self.quote(index_name)} ON {self.qtable(table_name)}"

    def drop_unique_sql(self, table_name: str, uc) -> str:
        if not uc.name:
            raise UnsupportedChangeError(f"cannot drop unnamed unique constraint on {table_name}")
        return f"ALTER TABLE {self.qtable(table_name)} DROP INDEX {self.quote(uc.name)}"

    def drop_fk_sql(self, table_name: str, fk: ForeignKeyIR) -> str:
        if not fk.name:
            raise UnsupportedChangeError(f"cannot drop unnamed foreign key on {table_name}")
        return f"ALTER TABLE {self.qtable(table_name)} DROP FOREIGN KEY {self.quote(fk.name)}"

    def drop_check_sql(self, table_name: str, ck) -> str:
        if not ck.name:
            raise UnsupportedChangeError(f"cannot drop unnamed check constraint on {table_name}")
        return f"ALTER TABLE {self.qtable(table_name)} DROP CHECK {self.quote(ck.name)}"

    def add_fk_sql(self, table_name: str, fk: ForeignKeyIR, *, not_valid: bool = False, name_override=None) -> str:
        return super().add_fk_sql(table_name, fk, not_valid=False, name_override=name_override)

    def add_check_sql(self, table_name: str, ck, *, not_valid: bool = False, name_override=None) -> str:
        return super().add_check_sql(table_name, ck, not_valid=False, name_override=name_override)

    def rename_table_sql(self, old_name: str, new_name: str) -> str:
        return f"RENAME TABLE {self.qtable(old_name)} TO {self.qtable(new_name)}"

    def validate_constraint_sql(self, table_name: str, name: str) -> list[str]:
        return []

    def create_enum_sql(self, enum: EnumIR) -> str:
        raise UnsupportedChangeError("MySQL enums are inline column types")
