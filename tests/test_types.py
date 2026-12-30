import pytest
from sqlalchemy import BigInteger, Boolean, DateTime, Float, Integer, Numeric, String, Text, Time, text
from sqlalchemy.dialects import mysql, postgresql, sqlite

from sqlmodel_sync.ir import canonical_expr
from sqlmodel_sync.types import compare_types, normalise_default, normalise_typed_default, type_info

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


def test_float_size_normalisation():
    from sqlalchemy import Float, REAL, Double

    # PostgreSQL: bare FLOAT is double precision; FLOAT(24)/REAL is single
    assert cmp(Float(), Double(), PG) == "equal"
    assert cmp(Float(), Float(), PG) == "equal"
    assert cmp(Float(precision=24), REAL(), PG) == "equal"
    assert cmp(REAL(), Float(precision=24), PG) == "equal"
    assert type_info(Float(), PG).size == 64
    assert type_info(Float(precision=24), PG).size == 32
    assert type_info(REAL(), PG).size == 32
    # MySQL: bare FLOAT is 32-bit single, DOUBLE is 64-bit
    assert type_info(Float(), MY).family == "float" and type_info(Float(), MY).size == 32
    assert type_info(Double(), MY).size == 64
    assert cmp(Float(), Float(), MY) == "equal"
    assert cmp(Float(), Double(), MY) == "widen"
    assert cmp(Double(), Float(), MY) == "narrow"
    # MySQL REAL is a synonym for DOUBLE, PostgreSQL REAL is 4-byte
    assert type_info(REAL(), MY).size == 64
    assert type_info(REAL(), PG).size == 32
    assert cmp(REAL(), Double(), MY) == "equal"


def test_boolean_mysql_tinyint1():
    tiny = mysql.TINYINT(display_width=1)
    assert cmp(tiny, Boolean(), MY) == "equal"
    assert cmp(Boolean(), Boolean(), MY) == "equal"


def test_mysql_unsigned_integer_classification():
    assert cmp(mysql.INTEGER(unsigned=True), mysql.BIGINT(unsigned=True), MY) == "widen"
    assert cmp(mysql.BIGINT(unsigned=True), mysql.INTEGER(unsigned=True), MY) == "narrow"
    assert cmp(mysql.INTEGER(unsigned=True), mysql.INTEGER(), MY) == "cast"
    assert cmp(mysql.DECIMAL(12, 2, unsigned=True), mysql.DECIMAL(12, 2), MY) == "cast"
    assert cmp(mysql.DECIMAL(12, 2, unsigned=True), mysql.DECIMAL(14, 2, unsigned=True), MY) == "widen"


def test_mysql_integer_display_width_ignored():
    reflected = mysql.INTEGER(display_width=11)
    assert cmp(reflected, Integer(), MY) == "equal"


def test_mysql_reflected_collation_is_ignored():
    reflected = mysql.VARCHAR(50, collation="utf8mb4_unicode_ci")
    info = type_info(reflected, MY)
    assert info.rendered == "VARCHAR(50)"
    assert info.family == "string" and info.length == 50
    assert cmp(reflected, String(50), MY) == "equal"


def test_pg_timestamp_precision():
    from sqlalchemy.dialects import postgresql as pg

    assert cmp(pg.TIMESTAMP(timezone=True, precision=3), DateTime(timezone=True), PG) == "cast"
    assert cmp(pg.TIMESTAMP(timezone=True, precision=6), DateTime(timezone=True), PG) == "equal"
    assert cmp(pg.TIMESTAMP(timezone=False, precision=3), DateTime(timezone=False), PG) == "cast"
    assert cmp(pg.TIMESTAMP(timezone=False, precision=6), DateTime(timezone=False), PG) == "equal"
    assert cmp(pg.TIME(timezone=False, precision=3), Time(), PG) == "cast"
    assert cmp(pg.TIME(timezone=False, precision=6), Time(), PG) == "equal"
    assert cmp(Time(timezone=True), pg.TIME(timezone=True, precision=3), PG) == "cast"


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
    # base normalisation keeps literal quotes; type-aware normalisation strips
    # them only for numeric / boolean columns (see normalise_typed_default test)
    assert normalise_default("'42'::integer", "postgresql") == "'42'"
    assert normalise_default("'-1'::integer", "postgresql") == "'-1'"
    assert normalise_default("'true'::boolean", "postgresql") == "'true'"
    assert normalise_default("'123'", "mysql") == "'123'"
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


def test_typed_default_normalisation():
    num = type_info(Numeric(12, 2), PG)
    assert normalise_typed_default(
        normalise_default("'0'::numeric", "postgresql"), num, "postgresql"
    ) == "0.00"
    assert normalise_typed_default(
        normalise_default("'0.00'", "mysql"), num, "mysql"
    ) == "0.00"
    assert normalise_typed_default(
        normalise_default("1.50", "postgresql"), num, "postgresql"
    ) == "1.50"
    assert normalise_typed_default(
        normalise_default("'1.5'", "mysql"), num, "mysql"
    ) == "1.50"

    bool_my = type_info(Boolean(), MY)
    assert normalise_typed_default(
        normalise_default("'1'", "mysql"), bool_my, "mysql"
    ) == "true"
    assert normalise_typed_default(
        normalise_default("'0'", "mysql"), bool_my, "mysql"
    ) == "false"
    bool_pg = type_info(Boolean(), PG)
    assert normalise_typed_default(
        normalise_default("'true'::boolean", "postgresql"), bool_pg, "postgresql"
    ) == "true"

    int_my = type_info(Integer(), MY)
    assert normalise_typed_default(
        normalise_default("'0'", "mysql"), int_my, "mysql"
    ) == "0"
    assert normalise_typed_default(
        normalise_default("'10'", "mysql"), int_my, "mysql"
    ) == "10"
    int_pg = type_info(Integer(), PG)
    assert normalise_typed_default(
        normalise_default("'2'::integer", "postgresql"), int_pg, "postgresql"
    ) == "2"

    flt = type_info(Float(), MY)
    assert normalise_typed_default(
        normalise_default("'1.50'", "mysql"), flt, "mysql"
    ) == "1.5"

    # string defaults keep quotes, so VARCHAR DEFAULT '123' stays a string
    str_t = type_info(String(20), PG)
    assert normalise_typed_default(
        normalise_default("'123'::character varying", "postgresql"), str_t, "postgresql"
    ) == "'123'"

    # MySQL YEAR / BIT defaults are reflected with quotes / bit literals
    year_t = type_info(mysql.YEAR(), MY)
    assert year_t.family == "year"
    assert normalise_typed_default(
        normalise_default("'2024'", "mysql"), year_t, "mysql"
    ) == "2024"
    bit_t = type_info(mysql.BIT(4), MY)
    assert bit_t.family == "bit"
    assert normalise_typed_default(
        normalise_default("b'0'", "mysql"), bit_t, "mysql"
    ) == "0"
    assert normalise_typed_default(
        normalise_default("0", "mysql"), bit_t, "mysql"
    ) == "0"
    assert normalise_typed_default(
        normalise_default("b'1010'", "mysql"), bit_t, "mysql"
    ) == "10"


def test_mysql_set_values_preserve_case():
    info = type_info(mysql.SET("a", "b"), MY)
    assert info.rendered == "SET('a','b')"
    assert cmp(mysql.SET("a", "b"), mysql.SET("a", "b"), MY) == "equal"
