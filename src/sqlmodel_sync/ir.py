"""Normalised intermediate representation (IR) of a database schema.

Both the desired schema (SQLModel / SQLAlchemy ``MetaData``) and the actual
schema (reflected from a live database) are converted into these immutable
objects before they are compared.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TypeInfo:
    """A dialect-normalised description of a column type."""

    rendered: str
    family: str
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    size: int | None = None
    timezone: bool | None = None
    enum_name: str | None = None

    def __str__(self) -> str:  # pragma: no cover - convenience
        return self.rendered


@dataclass(frozen=True)
class ColumnIR:
    name: str
    type: TypeInfo
    nullable: bool
    default: str | None = None
    comment: str | None = None
    primary_key: bool = False
    autoincrement: bool = False
    identity: bool = False
    computed: str | None = None
    renamed_from: str | None = None
    cast_expr: str | None = None
    raw: Any = field(default=None, compare=False, hash=False, repr=False)


@dataclass(frozen=True)
class IndexIR:
    """A database index.

    ``elements`` holds either plain column names (when the matching entry of
    ``element_is_column`` is True) or compiled SQL expressions.  The order of
    elements is significant.
    """

    name: str | None
    elements: tuple[str, ...]
    element_is_column: tuple[bool, ...]
    unique: bool = False
    where: str | None = None
    using: str | None = None
    include: tuple[str, ...] = ()
    explicit_name: bool = False
    opaque: bool = False
    raw_sql: str | None = field(default=None, compare=False, hash=False)

    @property
    def column_names(self) -> tuple[str, ...] | None:
        """Plain column names if the index is a simple column index."""
        if self.opaque or not all(self.element_is_column):
            return None
        return tuple(self.elements)

    def signature(self) -> tuple:
        elements = tuple(
            ("c", e) if is_col else ("e", canonical_expr(e))
            for e, is_col in zip(self.elements, self.element_is_column)
        )
        return (
            elements,
            bool(self.unique),
            canonical_expr(self.where) if self.where else None,
            (self.using or "").lower() or None,
            tuple(self.include),
        )


@dataclass(frozen=True)
class UniqueConstraintIR:
    name: str | None
    columns: tuple[str, ...]
    explicit_name: bool = False

    def signature(self) -> tuple:
        return tuple(sorted(self.columns))


@dataclass(frozen=True)
class ForeignKeyIR:
    name: str | None
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]
    ref_schema: str | None = None
    ondelete: str | None = None
    onupdate: str | None = None
    deferrable: bool | None = None
    initially: str | None = None
    match: str | None = None
    explicit_name: bool = False

    def signature(self) -> tuple:
        return (
            tuple(self.columns),
            self.ref_table,
            tuple(self.ref_columns),
            normalise_fk_action(self.ondelete),
            normalise_fk_action(self.onupdate),
            self.deferrable,
            (self.initially or "").upper() or None,
            (self.match or "").upper() or None,
        )


@dataclass(frozen=True)
class CheckConstraintIR:
    name: str | None
    sqltext: str
    explicit_name: bool = False

    def signature(self) -> tuple:
        return (canonical_expr(self.sqltext),)


@dataclass(frozen=True)
class EnumIR:
    name: str
    values: tuple[str, ...]
    schema: str | None = None


@dataclass(frozen=True)
class TableIR:
    name: str
    columns: tuple[ColumnIR, ...]
    primary_key: tuple[str, ...] = ()
    indexes: tuple[IndexIR, ...] = ()
    unique_constraints: tuple[UniqueConstraintIR, ...] = ()
    foreign_keys: tuple[ForeignKeyIR, ...] = ()
    check_constraints: tuple[CheckConstraintIR, ...] = ()
    comment: str | None = None
    schema: str | None = None
    renamed_from: str | None = None
    raw: Any = field(default=None, compare=False, hash=False, repr=False)

    def column(self, name: str) -> ColumnIR | None:
        for col in self.columns:
            if col.name == name:
                return col
        return None

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)


@dataclass(frozen=True)
class SchemaIR:
    tables: dict[str, TableIR] = field(default_factory=dict)
    enums: dict[str, EnumIR] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Defensive copy so callers can pass plain dicts.
        object.__setattr__(self, "tables", dict(self.tables))
        object.__setattr__(self, "enums", dict(self.enums))


# ---------------------------------------------------------------------------
# Canonicalisation helpers shared by the IR and the diff engine
# ---------------------------------------------------------------------------

_PREDICATE_HINT = re.compile(r"(?:=|<>|!=|<=|>=|<|>|\bis\b|\bin\b|\blike\b|\bbetween\b)", re.I)
_SIMPLE_PARENS = re.compile(r"(?<![A-Za-z0-9_])\(([^()]+)\)")
_BOOL_WORDS = re.compile(r"\b(?:and|or)\b", re.I)


def _simplify_predicate_parens(s: str) -> str:
    """Strip parentheses around simple predicates, e.g. ``(a >= 0)``.

    MySQL's CHECK reflection wraps every operand in parentheses:
    ``((`age` is null) or (`age` >= 0))``.  Removing only parentheses that
    contain a simple comparison (and no AND/OR) normalises that formatting
    without discarding meaningful boolean grouping or function calls.
    """
    out: list[str] = []
    i = 0
    in_quote = False
    segment_start = 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            if not in_quote:
                out.append(_simplify_unquoted(s[segment_start:i]))
                segment_start = i
            in_quote = not in_quote
            if not in_quote:
                out.append(s[segment_start:i + 1])
                segment_start = i + 1
        i += 1
    if in_quote:
        out.append(s[segment_start:])
    else:
        out.append(_simplify_unquoted(s[segment_start:]))
    return "".join(out)


def _simplify_unquoted(chunk: str) -> str:
    def repl(m: re.Match) -> str:
        inner = m.group(1).strip()
        if _BOOL_WORDS.search(inner):
            return m.group(0)
        if _PREDICATE_HINT.search(inner):
            return inner
        return m.group(0)
    return _SIMPLE_PARENS.sub(repl, chunk)


def canonical_expr(text: str | None) -> str:
    """Best-effort canonical form of an SQL expression / predicate."""
    if not text:
        return ""
    s = " ".join(str(text).split())
    s = _strip_outer_parens(s)
    s = _simplify_predicate_parens(s)
    # Lower-case only outside of single quoted literals.
    out: list[str] = []
    i = 0
    in_quote = False
    while i < len(s):
        ch = s[i]
        if ch == "'":
            in_quote = not in_quote
            out.append(ch)
        elif not in_quote and ch in ('"', "`"):
            # Ignore identifier quoting differences between model and reflection
            pass
        elif not in_quote:
            out.append(ch.lower())
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip()


def _strip_outer_parens(s: str) -> str:
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        balanced_outer = True
        in_quote = False
        for i, ch in enumerate(s):
            if ch == "'":
                in_quote = not in_quote
            elif not in_quote:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0 and i != len(s) - 1:
                        balanced_outer = False
                        break
        if not balanced_outer or depth != 0:
            break
        s = s[1:-1].strip()
    return s


def normalise_fk_action(action: str | None) -> str | None:
    if action is None:
        return None
    up = str(action).strip().upper().replace("_", " ")
    if up in ("", "NO ACTION"):
        return None
    return up
