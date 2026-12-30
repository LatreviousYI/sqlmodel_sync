import pytest
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, Numeric, String, Text, text
from sqlalchemy.dialects import mysql, postgresql, sqlite

from sqlmodel_sync.ir import canonical_expr
from sqlmodel_sync.types import compare_types, normalise_default, type_info

PG = postgresql.dialect()
MY = mysql.dialect()
SQ = sqlite.dialect()


def cmp(actual_type, desired_type, dialect):
    return compare_types(type_info(actual_type, dialect), type_info(desired_type, dialect))


def test_string_widen_narrow_and_text():
    assert cmp(String(50), String(100), SQ) == "widen"
    assert cmp(String(100), String(50), SQ) == "narrow"
    assert cmp(String(50), String(50), SQ) == "equal"
    assert cmp(String(50), Text(), SQ) == "widen"
    assert cmp(Text(), String(50), SQ) == "narrow"
    assert cmp(String(50), Integer(), SQ) == "cast"


def test_integer_widen_and_narrow_pg():
    assert cmp(Integer(), BigInteger(), PG) == "widen"
    assert cmp(BigInteger(), Integer(), PG) == "narrow"
    assert cmp(Integer(), Integer(), PG) == "equal"


def test_numeric_precision():
    assert cmp(Numeric(10, 2), Numeric(12, 2), PG) == "widen"
    assert cmp(Numeric(12, 2), Numeric(10, 2), PG) == "narrow"
    assert cmp(Numeric(10, 2), Numeric(10, 4), PG) == "cast"
    assert cmp(Numeric(10, 2), Numeric(13, 4), PG) == "widen"


def test_pg_float_normalisation():
    from sqlalchemy import Float, REAL, Double

    assert cmp(Float(), Double(), PG) == "equal"
    assert cmp(Float(), Float(), PG) == "equal"
    assert cmp(Float(precision=24), REAL(), PG) == "equal"
    assert cmp(REAL(), Float(precision=24), PG) == "equal"
    assert type_info(Float(), PG).family == "float" and type_info(Float(), PG).size == 64
    assert type_info(Float(precision=24), PG).size == 32
    assert type_info(REAL(), PG).size == 32
    # MySQL keeps FLOAT as FLOAT family/size
    assert type_info(Float(), MY).family == "float" and type_info(Float(), MY).size == 64


def test_boolean_mysql_tinyint1():
    tiny = mysql.TINYINT(display_width=1)
    assert cmp(tiny, Boolean(), MY) == "equal"
    assert cmp(Boolean(), Boolean(), MY) == "equal"


def test_mysql_integer_display_width_ignored():
    reflected = mysql.INTEGER(display_width=11)
    assert cmp(reflected, Integer(), MY) == "equal"


def test_mysql_reflected_collation_is_ignored():
    reflected = mysql.VARCHAR(50, collation="utf8mb4_unicode_ci")
    info = type_info(reflected, MY)
    assert info.rendered == "VARCHAR(50)"
    assert info.family == "string" and info.length == 50
    assert cmp(reflected, String(50), MY) == "equal"


def test_datetime_timezone_change_is_cast():
    assert cmp(DateTime(timezone=False), DateTime(timezone=True), PG) == "cast"
    assert cmp(DateTime(timezone=True), DateTime(timezone=True), PG) == "equal"
    # MySQL TYPE distinction / fractional-second precision are type changes
    assert cmp(mysql.TIMESTAMP(), mysql.DATETIME(), MY) == "cast"
    assert cmp(mysql.DATETIME(fsp=6), DateTime(), MY) == "cast"
    assert cmp(mysql.DATETIME(fsp=6), mysql.DATETIME(fsp=6), MY) == "equal"


def test_json_and_jsonb_is_cast():
    assert cmp(postgresql.JSON(), postgresql.JSONB(), PG) == "cast"
    assert cmp(postgresql.JSONB(), postgresql.JSONB(), PG) == "equal"


def test_pg_enum_comparison():
    a = postgresql.ENUM("a", "b", name="mood")
    b = postgresql.ENUM("a", "b", name="mood")
    c = postgresql.ENUM("x", name="other")
    assert cmp(a, b, PG) == "equal"
    assert cmp(a, c, PG) == "cast"


def test_mysql_enum_values():
    a = mysql.ENUM("a", "b")
    b = mysql.ENUM("a", "b")
    c = mysql.ENUM("a", "c")
    assert cmp(a, b, MY) == "equal"
    assert cmp(a, c, MY) == "cast"


def test_normalise_default_pg_casts():
    assert normalise_default("'abc'::character varying", "postgresql") == "'abc'"
    assert normalise_default("('abc'::character varying)", "postgresql") == "'abc'"
    assert normalise_default("'42'::integer", "postgresql") == "42"
    assert normalise_default("'-1'::integer", "postgresql") == "-1"
    assert normalise_default("'true'::boolean", "postgresql") == "true"
    assert normalise_default("now()", "postgresql") == "current_timestamp"
    assert normalise_default("NOW()", "mysql") == "current_timestamp"
    assert normalise_default("CURRENT_TIMESTAMP", "mysql") == "current_timestamp"
    assert normalise_default("CURRENT_TIMESTAMP()", "mysql") == "current_timestamp"
    assert normalise_default("now(6)", "mysql") == "current_timestamp(6)"
    assert normalise_default("CURRENT_TIMESTAMP(6)", "mysql") == "current_timestamp(6)"
    assert normalise_default("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP", "mysql") == (
        "current_timestamp on update current_timestamp"
    )
    assert normalise_default("'now()'", "mysql") == "'now()'"
    assert normalise_default("CURRENT_TIMESTAMP", "postgresql") == "current_timestamp"
    assert normalise_default("nextval('seq'::regclass)", "postgresql") == "nextval('seq'::regclass)"
    assert normalise_default(None, "postgresql") is None


def test_canonical_expr():
    assert canonical_expr("  ( LENGTH(name) > 0 ) ") == "length(name) > 0"
    assert canonical_expr("Age >= 0") == "age >= 0"
    assert canonical_expr("status = 'ACTIVE'") == "status = 'ACTIVE'"
    assert canonical_expr("(a > 1) AND (b > 2)") == "a > 1 and b > 2"
    assert canonical_expr("((`age` is null) or (`age` >= 0))") == "age is null or age >= 0"
    assert canonical_expr("(a OR b) AND c") == "(a or b) and c"
    assert canonical_expr("length(name) > 0") == "length(name) > 0"
    assert canonical_expr("(`identity_code` in (_utf8mb4'admin',_utf8mb4'manager',_utf8mb4'expert'))") == (
        "identity_code in ('admin','manager','expert')"
    )
    assert canonical_expr(
        "identity_code::text = ANY (ARRAY['admin'::character varying, "
        "'manager'::character varying, 'expert'::character varying]::text[])"
    ) == "identity_code in ('admin','manager','expert')"
    assert canonical_expr("identity_code IN ('admin', 'manager', 'expert')") == (
        "identity_code in ('admin','manager','expert')"
    )
    assert canonical_expr(None) == ""
