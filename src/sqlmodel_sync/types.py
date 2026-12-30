"""Dialect-aware column type normalisation and comparison."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import types as sa_types
from sqlalchemy.engine import Dialect

from .ir import TypeInfo

_INT_BITS = {
    "TINYINT": 8,
    "SMALLINT": 16,
    "MEDIUMINT": 24,
    "INTEGER": 32,
    "BIGINT": 64,
}

_TEXT_TYPES = {"TEXT", "TINYTEXT", "MEDIUMTEXT", "LONGTEXT", "CLOB", "NCLOB"}


def type_info(type_: Any, dialect: Dialect) -> TypeInfo:
    """Normalise a SQLAlchemy type object (desired or reflected)."""
    dialect_name = dialect.name

    # Enumerations are real standalone types only on PostgreSQL and MySQL.
    if isinstance(type_, sa_types.Enum) and dialect_name in ("postgresql", "mysql"):
        values = tuple(str(v) for v in (type_.enums or ()))
        if dialect_name == "postgresql":
            name = type_.name or ""
            return TypeInfo(
                rendered=f"ENUM({name})",
                family="enum",
                enum_name=name,
            )
        rendered = "ENUM(" + ",".join(f"'{v}'" for v in values) + ")"
        return TypeInfo(rendered=rendered, family="enum", enum_name=type_.name, length=len(values))

    compiled = str(type_.compile(dialect=dialect))
    rendered = _normalise_rendered(compiled, dialect_name)

    if rendered in ("BOOLEAN",):
        return TypeInfo(rendered=rendered, family="boolean")

    base, args = _split_args(rendered)
    if base == "YEAR":
        return TypeInfo(rendered=rendered, family="year")
    if base in ("BIT", "BIT VARYING"):
        nums = [int(a) for a in re.findall(r"\d+", args or "")]
        return TypeInfo(rendered=rendered, family="bit", length=nums[0] if nums else 1)
    nums = [int(a) for a in re.findall(r"\d+", args or "")]

    if base in ("VARCHAR", "CHAR", "NVARCHAR", "NCHAR", "STRING"):
        length = nums[0] if nums else None
        return TypeInfo(rendered=rendered, family="string", length=length)
    if base in _TEXT_TYPES:
        return TypeInfo(rendered=rendered, family="text")

    # MySQL numeric types can carry an UNSIGNED suffix (e.g. "INTEGER UNSIGNED",
    # "DECIMAL(12, 2) UNSIGNED").  Strip it for family/size classification;
    # compare_types() still compares the rendered UNSIGNED suffix to detect
    # signed<->unsigned changes.
    core_base = base[: -len(" UNSIGNED")].strip() if base.endswith(" UNSIGNED") else base
    if core_base in _INT_BITS:
        return TypeInfo(rendered=rendered, family="integer", size=_INT_BITS[core_base])
    if core_base in ("NUMERIC", "DECIMAL"):
        precision = nums[0] if nums else None
        scale = nums[1] if len(nums) > 1 else (0 if precision is not None else None)
        return TypeInfo(rendered=rendered, family="numeric", precision=precision, scale=scale)
    if core_base in ("DOUBLE", "REAL", "FLOAT"):
        if core_base == "DOUBLE":
            size = 64
        elif core_base == "REAL":
            # PostgreSQL REAL is 4-byte single precision; MySQL REAL is a
            # synonym for DOUBLE (8-byte) and SQLite REAL is 8-byte.
            size = 32 if dialect_name == "postgresql" else 64
        elif nums:
            # FLOAT(p): p <= 24 is single precision, otherwise double precision
            # (PostgreSQL FLOAT(24)=REAL, FLOAT(53)/bare FLOAT=DOUBLE PRECISION;
            # MySQL FLOAT(p) follows the same 0-24 / 25-53 rule).
            size = 32 if nums[0] <= 24 else 64
        else:
            # Bare FLOAT: PostgreSQL treats it as double precision, while
            # MySQL FLOAT is a 32-bit single precision type.
            size = 32 if dialect_name in ("mysql", "mariadb") else 64
        return TypeInfo(rendered=rendered, family="float", size=size)
    if base in ("TIMESTAMP", "DATETIME", "TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITHOUT TIME ZONE"):
        tz = True if "WITH TIME ZONE" in base else (False if "TIMESTAMP" in base or "DATETIME" in base else None)
        return TypeInfo(rendered=rendered, family="datetime", timezone=tz)
    if base in ("DATE",):
        return TypeInfo(rendered=rendered, family="date")
    if base.startswith("TIME"):
        tz = "WITH TIME ZONE" in base
        return TypeInfo(rendered=rendered, family="time", timezone=tz)
    if base in ("INTERVAL",):
        return TypeInfo(rendered=rendered, family="interval")
    if base in ("JSON", "JSONB"):
        return TypeInfo(rendered=rendered, family="json")
    if base in ("BLOB", "BYTEA", "VARBINARY", "BINARY", "LARGEBINARY", "MEDIUMBLOB", "LONGBLOB", "TINYBLOB"):
        length = nums[0] if nums else None
        return TypeInfo(rendered=rendered, family="binary", length=length)
    if base in ("UUID", "UNIQUEIDENTIFIER"):
        return TypeInfo(rendered=rendered, family="uuid")
    return TypeInfo(rendered=rendered, family="other")


def _upper_outside_single_quotes(text: str) -> str:
    text = " ".join(str(text).split())
    out: list[str] = []
    in_quote = False
    for ch in text:
        if ch == "'":
            in_quote = not in_quote
            out.append(ch)
        else:
            out.append(ch if in_quote else ch.upper())
    return "".join(out)


def _normalise_rendered(compiled: str, dialect_name: str) -> str:
    # Upper-case type keywords but preserve literal contents (e.g. MySQL
    # SET('a','b') values must not become SET('A','B')).
    s = _upper_outside_single_quotes(str(compiled))
    # MySQL display widths on integer types carry no meaning.
    if dialect_name == "mysql":
        # Column-level collation / charset is not managed by this library; strip
        # the reflection suffix so VARCHAR(50) COLLATE ... == VARCHAR(50).
        s = re.sub(r"\s+CHARACTER SET\s+\S+", "", s)
        s = re.sub(r"\s+COLLATE\s+\S+", "", s)
        if re.fullmatch(r"TINYINT\(1\)(?:\s+UNSIGNED)?", s):
            return "BOOLEAN" if "UNSIGNED" not in s else "TINYINT UNSIGNED"
        s = re.sub(r"^(TINYINT|SMALLINT|MEDIUMINT|INTEGER|BIGINT)\(\d+\)", r"\1", s)
        s = re.sub(r"^INT\(\d+\)", "INTEGER", s)
        s = re.sub(r"^INTEGER\b", "INTEGER", s)
        s = re.sub(r"^INT\b", "INTEGER", s)
    s = re.sub(r"^INT4\b", "INTEGER", s)
    s = re.sub(r"^INT8\b", "BIGINT", s)
    s = re.sub(r"^INT2\b", "SMALLINT", s)
    s = re.sub(r"^INT\b", "INTEGER", s)
    s = re.sub(r"^INTEGER\((\d+)\)$", "INTEGER", s)
    s = re.sub(r"^CHARACTER VARYING", "VARCHAR", s)
    s = re.sub(r"^CHARACTER\b", "CHAR", s)
    s = re.sub(r"^DOUBLE PRECISION\b", "DOUBLE", s)
    s = re.sub(r"^BOOL\b", "BOOLEAN", s)
    s = re.sub(r"^DECIMAL\b", "NUMERIC", s)
    s = re.sub(r"^TIMESTAMPTZ\b", "TIMESTAMP WITH TIME ZONE", s)
    s = re.sub(r"^TIMESTAMP WITHOUT TIME ZONE$", "TIMESTAMP", s)
    s = re.sub(r"^TIME WITHOUT TIME ZONE$", "TIME", s)
    s = re.sub(r"^TIMESTAMP\((\d+)\) WITHOUT TIME ZONE$", r"TIMESTAMP(\1)", s)
    s = re.sub(r"^TIME\((\d+)\) WITHOUT TIME ZONE$", r"TIME(\1)", s)
    if dialect_name == "postgresql":
        # PostgreSQL defaults fractional-second precision to 6 microseconds:
        # TIMESTAMP(6) == TIMESTAMP, TIMESTAMP(6) WITH TIME ZONE == TIMESTAMP WITH
        # TIME ZONE. Other precisions (e.g. TIMESTAMP(3)) are distinct and must
        # stay distinguishable so they are reported as a type change.
        s = re.sub(r"^TIMESTAMP\(6\) WITH TIME ZONE$", "TIMESTAMP WITH TIME ZONE", s)
        s = re.sub(r"^TIMESTAMP\(6\) WITHOUT TIME ZONE$", "TIMESTAMP", s)
        s = re.sub(r"^TIMESTAMP\(6\)$", "TIMESTAMP", s)
        s = re.sub(r"^TIME\(6\) WITH TIME ZONE$", "TIME WITH TIME ZONE", s)
        s = re.sub(r"^TIME\(6\) WITHOUT TIME ZONE$", "TIME", s)
        s = re.sub(r"^TIME\(6\)$", "TIME", s)
    s = re.sub(r"\s+UNSIGNED$", " UNSIGNED", s)
    return s


def _split_args(rendered: str) -> tuple[str, str | None]:
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*(.*)$", rendered)
    if m:
        base = (m.group(1) + " " + m.group(3)).strip()
        return base, m.group(2)
    return rendered, None


def compare_types(actual: TypeInfo, desired: TypeInfo) -> str:
    """Return ``equal``, ``widen``, ``narrow`` or ``cast``.

    ``actual`` and ``desired`` must have been produced for the same dialect.
    """
    if actual == desired:
        return "equal"
    if actual.rendered == desired.rendered and actual.family == desired.family:
        return "equal"

    a, d = actual.family, desired.family

    if a == d == "string":
        if actual.rendered.endswith(" UNSIGNED") != desired.rendered.endswith(" UNSIGNED"):
            return "cast"
        al, dl = actual.length, desired.length
        if al == dl:
            return "equal"
        if dl is None:  # VARCHAR without length == unlimited
            return "widen"
        if al is None:
            return "narrow"
        return "widen" if dl > al else "narrow"

    if {a, d} <= {"string", "text"}:
        if a == "text" and d == "text":
            return "equal" if actual.rendered == desired.rendered else "cast"
        return "widen" if d == "text" else "narrow"

    if a == d == "integer":
        if actual.rendered.endswith(" UNSIGNED") != desired.rendered.endswith(" UNSIGNED"):
            return "cast"
        if actual.size == desired.size:
            return "equal"
        assert actual.size is not None and desired.size is not None
        return "widen" if desired.size > actual.size else "narrow"

    if a == d == "numeric":
        if actual.rendered.endswith(" UNSIGNED") != desired.rendered.endswith(" UNSIGNED"):
            return "cast"
        if actual.rendered == desired.rendered:
            return "equal"
        ap, aps = actual.precision, actual.scale or 0
        dp, dps = desired.precision, desired.scale or 0
        if dp is None and ap is None:
            return "equal" if actual.rendered == desired.rendered else "cast"
        if dp is None and ap is not None:
            return "widen"
        if ap is None and dp is not None:
            return "narrow"
        assert ap is not None and dp is not None
        a_int, d_int = ap - aps, dp - dps
        if d_int >= a_int and dps >= aps:
            return "widen"
        if d_int <= a_int and dps <= aps:
            return "narrow"
        return "cast"

    if a == d == "float":
        # FLOAT / DOUBLE PRECISION / REAL are equivalent spellings when they
        # have the same storage size; compare by size only.
        if actual.size == desired.size:
            return "equal"
        assert actual.size is not None and desired.size is not None
        return "widen" if desired.size > actual.size else "narrow"

    if a == d == "binary":
        al, dl = actual.length, desired.length
        if al == dl:
            return "equal" if actual.rendered == desired.rendered else "cast"
        if dl is None:
            return "widen"
        if al is None:
            return "narrow"
        return "widen" if dl > al else "narrow"

    if a == d == "datetime":
        if actual.timezone != desired.timezone:
            return "cast"
        # TIMESTAMP vs DATETIME, or different fractional-second precision.
        return "equal" if actual.rendered == desired.rendered else "cast"

    if a == d == "time":
        if actual.timezone != desired.timezone:
            return "cast"
        return "equal" if actual.rendered == desired.rendered else "cast"

    if a == d == "json":
        return "cast"

    if a == d == "enum":
        return "equal" if actual.rendered == desired.rendered else "cast"

    return "cast"


def normalise_default(text: str | None, dialect_name: str) -> str | None:
    """Canonicalise a server-side DEFAULT expression for comparison.

    Reflection returns dialect-specific rendering (``'abc'::character varying``
    on PostgreSQL, ``'abc'`` on SQLite/MySQL).  We only compare *server*
    defaults; Python-side defaults never reach the database schema.
    """
    if text is None:
        return None
    s = " ".join(str(text).split()).strip()
    if not s:
        return None
    from .ir import _strip_outer_parens

    s = _strip_outer_parens(s)
    if dialect_name == "postgresql":
        s = _strip_toplevel_pg_cast(s)
        s = _strip_outer_parens(s)
    # lower-case outside single quoted literals
    out: list[str] = []
    in_quote = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            in_quote = not in_quote
            out.append(ch)
        else:
            out.append(ch if in_quote else ch.lower())
        i += 1
    lowered = "".join(out).strip()
    # Normalise equivalent current-time spellings outside string literals so
    # e.g. func.now() and reflection's CURRENT_TIMESTAMP compare equal.
    return _map_outside_quotes(lowered, lambda part: _normalise_time_expr(part, dialect_name))


def _map_outside_quotes(s: str, fn) -> str:
    parts: list[str] = []
    in_quote = False
    start = 0
    i = 0
    while i < len(s):
        if s[i] == "'":
            if not in_quote:
                parts.append(fn(s[start:i]))
                start = i
            in_quote = not in_quote
            if not in_quote:
                parts.append(s[start:i + 1])
                start = i + 1
        i += 1
    parts.append(s[start:] if in_quote else fn(s[start:]))
    return "".join(parts)


def _normalise_time_expr(part: str, dialect_name: str) -> str:
    part = re.sub(r"\bcurrent_timestamp\(\s*\)", "current_timestamp", part)
    if dialect_name in ("mysql", "mariadb"):
        part = re.sub(r"\bnow\(\s*\)", "current_timestamp", part)
        part = re.sub(r"\bnow\(\s*(\d+)\s*\)", r"current_timestamp(\1)", part)
        part = re.sub(r"\blocaltime(?:stamp)?\(\s*\)", "current_timestamp", part)
    elif dialect_name == "postgresql":
        part = re.sub(r"\bnow\(\s*\)", "current_timestamp", part)
    return part


def _strip_toplevel_pg_cast(s: str) -> str:
    depth = 0
    in_single = False
    in_double = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == ":" and i + 1 < len(s) and s[i + 1] == ":" and depth == 0:
                return s[:i].strip()
        i += 1
    return s



def normalise_typed_default(value: str | None, t: TypeInfo, dialect_name: str) -> str | None:
    """Type-aware canonicalisation of a server default after ``normalise_default``.

    SQLAlchemy/DB reflection expands literals differently by column type:
    MySQL reflects BOOLEAN DEFAULT true as ``'1'`` and NUMERIC(12,2) DEFAULT 0
    as ``'0.00'``; PostgreSQL reflects ``'42'::integer`` with a cast.  This
    function compares the *value* using the column type, while leaving the
    original quoting intact for string columns (so a VARCHAR default '123'
    is never emitted as unquoted 123).
    """
    if value is None:
        return None
    s = str(value).strip()

    def unquote(v: str) -> str:
        if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
            return v[1:-1]
        return v

    if t.family == "boolean":
        x = unquote(s).strip().lower()
        if x in ("true", "1", "t", "yes", "on"):
            return "true"
        if x in ("false", "0", "f", "no", "off"):
            return "false"
        return value

    if t.family == "year":
        x = unquote(s).strip()
        if re.fullmatch(r"[+-]?\d+", x):
            return str(int(x))
        return value

    if t.family == "bit":
        # MySQL stores BIT defaults as bit literals (b'0', b'1010'); PostgreSQL
        # can reflect them as B'0101'.  Compare by numeric value.
        x = s.strip()
        m = re.fullmatch(r"[bB]'([01]+)'", x)
        if m:
            return str(int(m.group(1), 2))
        x = unquote(x).strip()
        if re.fullmatch(r"\d+", x):
            return str(int(x))
        return value

    if t.family in ("integer", "numeric", "float"):
        x = unquote(s).strip()
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", x):
            try:
                d = Decimal(x)
            except InvalidOperation:
                return value
            if d == 0:
                d = Decimal(0)
            try:
                if t.family == "numeric" and t.scale is not None:
                    quantum = Decimal(1).scaleb(-t.scale)
                    d = d.quantize(quantum)
                    return format(d, "f")
                return format(d.normalize(), "f")
            except InvalidOperation:
                return value
    return value
