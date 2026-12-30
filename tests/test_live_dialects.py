"""Live database integration tests.

Enabled when the following environment variables are set:

    SQLMODEL_SYNC_TEST_PG_DSN     e.g. postgresql+psycopg://user:pass@host:5432/postgres
    SQLMODEL_SYNC_TEST_MYSQL_DSN  e.g. mysql+pymysql://user:pass@host:3306/

Each test creates an isolated PostgreSQL schema / MySQL database, runs the
library against it, and drops the isolated namespace afterwards.  Existing
databases and schemas are never modified.
"""

from __future__ import annotations

import asyncio
import os
import secrets

import pytest
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from sqlmodel_sync import Policy, async_sync_schema, sync_schema
from sqlmodel_sync.locking import MigrationLock

PG_DSN = os.environ.get("SQLMODEL_SYNC_TEST_PG_DSN")
MYSQL_DSN = os.environ.get("SQLMODEL_SYNC_TEST_MYSQL_DSN")


@pytest.fixture(params=["postgresql", "mysql"])
def live_db(request):
    dialect = request.param
    ns = "sqlmodel_sync_it_" + secrets.token_hex(4)
    if dialect == "postgresql":
        if not PG_DSN:
            pytest.skip("SQLMODEL_SYNC_TEST_PG_DSN not set")
        admin = create_engine(PG_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{ns}"')
        engine = create_engine(PG_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})

        @event.listens_for(engine, "connect")
        def _set_search_path(dbapi_connection, _record):
            with dbapi_connection.cursor() as cur:
                cur.execute(f'SET search_path TO "{ns}"')
            # SET is transactional in PostgreSQL; commit it so a pool rollback
            # when the connection is returned does not discard the search_path.
            dbapi_connection.commit()

        try:
            yield dialect, engine, ns
        finally:
            engine.dispose()
            with admin.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{ns}" CASCADE')
            admin.dispose()
    else:
        if not MYSQL_DSN:
            pytest.skip("SQLMODEL_SYNC_TEST_MYSQL_DSN not set")
        admin = create_engine(MYSQL_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{ns}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        engine = create_engine(admin.url.set(database=ns), pool_pre_ping=True)
        try:
            yield dialect, engine, ns
        finally:
            engine.dispose()
            with admin.begin() as conn:
                conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{ns}`")
            admin.dispose()


def cols(engine, table):
    return {c["name"]: c for c in inspect(engine).get_columns(table)}


def scalar(engine, sql):
    with engine.connect() as conn:
        return conn.execute(text(sql)).scalar()


def rows(engine, sql):
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql)).all()]


def assert_no_ops(result, allow_notices=False):
    assert result.plan.ops == [], result.explain()
    assert result.skipped == [], [s.describe() for s in result.skipped]
    if not allow_notices:
        assert result.notices == [], [n.describe() for n in result.notices]


# ---------------------------------------------------------------------------
# Generic tests (run against both PostgreSQL and MySQL)
# ---------------------------------------------------------------------------

def _schema_v1():
    m = MetaData()
    Table(
        "team", m,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False, index=True),
        Column("code", String(20), nullable=False),
        UniqueConstraint("code", name="uq_team_code"),
        comment="team table",
    )
    Table(
        "hero", m,
        Column("id", Integer, primary_key=True),
        Column("team_id", Integer, nullable=True),
        Column("name", String(50), nullable=False, index=True, comment="hero name"),
        Column("email", String(100), nullable=False),
        Column("age", Integer, nullable=True),
        ForeignKeyConstraint(["team_id"], ["team.id"], name="fk_hero_team", ondelete="SET NULL"),
        UniqueConstraint("email", name="uq_hero_email"),
        CheckConstraint("age IS NULL OR age >= 0", name="ck_hero_age"),
        comment="hero table",
    )
    return m


def test_live_create_idempotent_and_enforce_constraints(live_db):
    dialect, engine, _ns = live_db
    m = _schema_v1()
    result = sync_schema(engine, m)
    assert result.ok and not result.blocked and result.skipped == []
    assert [op.kind for op in result.applied].count("CreateTable") == 2
    assert [op.kind for op in result.applied].count("CreateIndex") == 2
    assert result.history_recorded is True

    insp = inspect(engine)
    assert {"team", "hero", "_sqlmodel_sync_log"} <= set(insp.get_table_names())
    team_cols = cols(engine, "team")
    assert team_cols["name"]["type"].length == 50
    assert team_cols["name"]["nullable"] is False
    hero_cols = cols(engine, "hero")
    assert hero_cols["name"].get("comment") == "hero name"
    assert insp.get_table_comment("team")["text"] == "team table"
    assert any(i["name"] == "ix_team_name" for i in insp.get_indexes("team"))
    assert any(i["name"] == "ix_hero_name" for i in insp.get_indexes("hero"))
    assert any(u["column_names"] == ["code"] for u in insp.get_unique_constraints("team"))
    assert any(u["column_names"] == ["email"] for u in insp.get_unique_constraints("hero"))
    fks = {fk["name"]: fk for fk in insp.get_foreign_keys("hero")}
    assert "fk_hero_team" in fks and fks["fk_hero_team"]["options"].get("ondelete") == "SET NULL"
    checks = {c["name"]: c for c in insp.get_check_constraints("hero")}
    assert "ck_hero_age" in checks

    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO team (id, name, code) VALUES (1, 'alpha', 'T1')")
        conn.exec_driver_sql(
            "INSERT INTO hero (id, team_id, name, email, age) VALUES (1, 1, 'h1', 'a@example.com', 20)"
        )
    for bad in (
        "INSERT INTO team (id, name, code) VALUES (2, 'beta', 'T1')",
        "INSERT INTO hero (id, team_id, name, email, age) VALUES (2, 1, 'h2', 'a@example.com', 20)",
        "INSERT INTO hero (id, team_id, name, email, age) VALUES (3, 1, 'h3', 'c@example.com', -1)",
        "INSERT INTO hero (id, team_id, name, email, age) VALUES (4, 999, 'h4', 'd@example.com', 20)",
    ):
        with pytest.raises(SQLAlchemyError):
            with engine.begin() as conn:
                conn.exec_driver_sql(bad)

    second = sync_schema(engine, m)
    assert_no_ops(second, allow_notices=(dialect == "mysql"))
    if dialect == "mysql":
        assert all(n.kind in ("implicit_index",) for n in second.notices)
    assert scalar(engine, "SELECT COUNT(*) FROM _sqlmodel_sync_log") == 1


def test_live_add_column_default_and_not_null_block(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("name", String(50), nullable=False))
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, name) VALUES (1, 'a')")

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("age", Integer, nullable=True),
        Column("note", String(20), nullable=False),
    )
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 1
    assert "without a server_default" in result.blocked[0].block_reason
    assert any(op.kind == "AddColumn" and op.column.name == "age" for op in result.applied)
    assert "note" not in cols(engine, "t")
    assert rows(engine, "SELECT id, name, age FROM t") == [(1, "a", None)]

    v3 = MetaData()
    Table(
        "t", v3,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("age", Integer, nullable=True),
        Column("note", String(20), nullable=False, server_default=text("'pending'")),
    )
    result = sync_schema(engine, v3)
    assert len(result.applied) == 1
    assert rows(engine, "SELECT id, name, note FROM t") == [(1, "a", "pending")]
    assert cols(engine, "t")["note"]["nullable"] is False
    assert_no_ops(sync_schema(engine, v3), allow_notices=(dialect == "mysql"))


def test_live_modify_column_widen_tighten_default_comment(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("v", String(50), nullable=True),
        Column("score", Integer, nullable=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, v, score) VALUES (1, 'a', 10), (2, 'b', 20)")

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("v", String(100), nullable=False, server_default=text("'x'"), comment="v comment"),
        Column("score", Integer, nullable=True, server_default=text("0"), comment="score comment"),
    )
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    kinds = [op.kind for op in result.applied]
    assert kinds == ["AlterColumn", "AlterColumn"]
    tcols = cols(engine, "t")
    assert tcols["v"]["type"].length == 100
    assert tcols["v"]["nullable"] is False
    assert tcols["v"].get("comment") == "v comment"
    assert tcols["score"].get("comment") == "score comment"
    assert rows(engine, "SELECT id, v, score FROM t ORDER BY id") == [(1, "a", 10), (2, "b", 20)]
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))

    # Narrowing a VARCHAR requires explicit opt-in
    v3 = MetaData()
    Table(
        "t", v3,
        Column("id", Integer, primary_key=True),
        Column("v", String(50), nullable=False, server_default=text("'x'"), comment="v comment"),
        Column("score", Integer, nullable=True, server_default=text("0"), comment="score comment"),
    )
    default_plan = sync_schema(engine, v3, mode="plan")
    assert default_plan.plan.ops == []
    assert any("allow_narrow" in s.reason for s in default_plan.skipped)

    narrowed = sync_schema(engine, v3, policy=Policy(allow_narrow=True))
    assert len(narrowed.blocked) == 0, [op.block_reason for op in narrowed.blocked]
    assert [op.kind for op in narrowed.applied] == ["AlterColumn"]
    assert cols(engine, "t")["v"]["type"].length == 50
    assert rows(engine, "SELECT id, v FROM t ORDER BY id") == [(1, "a"), (2, "b")]
    assert_no_ops(sync_schema(engine, v3, policy=Policy(allow_narrow=True)), allow_notices=(dialect == "mysql"))


def test_live_narrow_and_cross_family_cast_prechecks(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("code", String(100), nullable=True),
        Column("num", String(20), nullable=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, code, num) VALUES (1, 'short', '12'), (2, 'this-is-far-too-long', '34')")

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("code", String(10), nullable=True),
        Column("num", Integer, nullable=True),
    )
    default_plan = sync_schema(engine, v2, mode="plan")
    assert default_plan.plan.ops == []
    reasons = " ".join(s.reason for s in default_plan.skipped)
    assert "allow_narrow" in reasons and "allow_cast" in reasons

    # allow_narrow only: the code narrowing is blocked by the too-long value;
    # the num conversion is still skipped as X.
    result = sync_schema(engine, v2, policy=Policy(allow_narrow=True))
    assert len(result.blocked) == 1
    assert "exceed length 10" in result.blocked[0].block_reason
    assert cols(engine, "t")["code"]["type"].length == 100
    assert rows(engine, "SELECT id, num FROM t WHERE id = 2") == [(2, "34")]
    assert any("allow_cast" in s.reason for s in result.skipped)

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE t SET code = 'ok' WHERE id = 2")
    policy = Policy(allow_narrow=True, allow_cast=True)
    result = sync_schema(engine, v2, policy=policy)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert [op.kind for op in result.applied] == ["AlterColumn", "AlterColumn"]
    assert cols(engine, "t")["code"]["type"].length == 10
    assert str(cols(engine, "t")["num"]["type"]).upper().startswith("INT")
    assert rows(engine, "SELECT id, code, num FROM t ORDER BY id") == [(1, "short", 12), (2, "ok", 34)]
    assert_no_ops(sync_schema(engine, v2, policy=policy), allow_notices=(dialect == "mysql"))


def test_live_add_unique_fk_check_with_prechecks(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table("parent", v1, Column("id", Integer, primary_key=True))
    Table(
        "child", v1,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("email", String(50), nullable=True),
        Column("age", Integer, nullable=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO parent (id) VALUES (1)")
        conn.exec_driver_sql(
            "INSERT INTO child (id, pid, email, age) VALUES "
            "(1, 999, 'dup@example.com', -5), (2, 999, 'dup@example.com', -5)"
        )

    v2 = MetaData()
    Table("parent", v2, Column("id", Integer, primary_key=True))
    Table(
        "child", v2,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("email", String(50), nullable=True),
        Column("age", Integer, nullable=True),
        UniqueConstraint("email", name="uq_child_email"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        CheckConstraint("age >= 0", name="ck_child_age"),
    )
    blocked = sync_schema(engine, v2)
    assert len(blocked.blocked) >= 1
    assert "duplicate" in blocked.blocked[0].block_reason
    insp = inspect(engine)
    assert not any(u["name"] == "uq_child_email" for u in insp.get_unique_constraints("child"))
    assert not any(f["name"] == "fk_child_pid" for f in insp.get_foreign_keys("child"))
    assert not any(c["name"] == "ck_child_age" for c in insp.get_check_constraints("child"))

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE child SET pid = 1, email = 'u1@example.com', age = 10 WHERE id = 1")
        conn.exec_driver_sql("UPDATE child SET pid = 1, email = 'u2@example.com', age = 12 WHERE id = 2")
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert sorted(op.kind for op in result.applied) == ["AddCheck", "AddForeignKey", "AddUnique"]
    insp = inspect(engine)
    assert any(u["name"] == "uq_child_email" for u in insp.get_unique_constraints("child"))
    fks = {f["name"]: f for f in insp.get_foreign_keys("child")}
    assert fks["fk_child_pid"]["options"].get("ondelete") == "SET NULL"
    assert any(c["name"] == "ck_child_age" for c in insp.get_check_constraints("child"))

    for bad in (
        "INSERT INTO child (id, pid, email, age) VALUES (3, 1, 'u1@example.com', 10)",
        "INSERT INTO child (id, pid, email, age) VALUES (4, 999, 'u4@example.com', 10)",
        "INSERT INTO child (id, pid, email, age) VALUES (5, 1, 'u5@example.com', -1)",
    ):
        with pytest.raises(SQLAlchemyError):
            with engine.begin() as conn:
                conn.exec_driver_sql(bad)

    # PG constraints are NOT VALID by default, but they still reflect and
    # enforce new writes; the second run must therefore be a no-op.
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_rename_table_and_column_with_index(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "users", v1,
        Column("id", Integer, primary_key=True),
        Column("old_name", String(20), index=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO users (id, old_name) VALUES (1, 'alice'), (2, 'bob')")

    v2 = MetaData()
    Table(
        "accounts", v2,
        Column("id", Integer, primary_key=True),
        Column("name", String(20), index=True, info={"sync": {"renamed_from": "old_name"}}),
        info={"sync": {"renamed_from": "users"}},
    )
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0
    kinds = [op.kind for op in result.applied]
    assert "RenameTable" in kinds and "RenameColumn" in kinds
    assert "AddColumn" not in kinds and "CreateTable" not in kinds
    assert "users" not in inspect(engine).get_table_names()
    assert rows(engine, "SELECT id, name FROM accounts ORDER BY id") == [(1, "alice"), (2, "bob")]
    assert any(i["column_names"] == ["name"] for i in inspect(engine).get_indexes("accounts"))
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_extra_objects_never_dropped(live_db):
    dialect, engine, _ns = live_db
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE extra_parent (id VARCHAR(10) PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, a VARCHAR(10), legacy VARCHAR(10), "
            "CONSTRAINT uq_extra UNIQUE (a), "
            "CONSTRAINT ck_extra CHECK (length(a) > 0), "
            "CONSTRAINT fk_extra FOREIGN KEY (a) REFERENCES extra_parent (id))"
        )
        conn.exec_driver_sql("CREATE INDEX ix_extra ON t (legacy)")
        conn.exec_driver_sql("INSERT INTO extra_parent (id) VALUES ('p1')")
        conn.exec_driver_sql("INSERT INTO t (id, a, legacy) VALUES (1, 'p1', 'keep-me')")

    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("a", String(10), nullable=True))
    result = sync_schema(engine, desired)
    assert result.plan.ops == []
    skipped = "\n".join(s.describe() for s in result.skipped)
    assert "column legacy" in skipped
    assert "index ix_extra" in skipped
    assert "unique constraint uq_extra" in skipped
    assert "check constraint ck_extra" in skipped
    assert "foreign key ('a',)" in skipped
    assert "table extra_parent" in skipped
    assert all(s.level.code == "D" for s in result.skipped)

    insp = inspect(engine)
    assert "legacy" in cols(engine, "t")
    assert any(i["name"] == "ix_extra" for i in insp.get_indexes("t"))
    assert any(u["name"] == "uq_extra" for u in insp.get_unique_constraints("t"))
    assert any(c["name"] == "ck_extra" for c in insp.get_check_constraints("t"))
    assert any(f["name"] == "fk_extra" for f in insp.get_foreign_keys("t"))
    assert rows(engine, "SELECT id, a, legacy FROM t") == [(1, "p1", "keep-me")]


def _replace_v1():
    m = MetaData()
    Table("parent", m, Column("id", Integer, primary_key=True))
    Table(
        "child", m,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("code", String(10), nullable=True),
        Column("alt", String(10), nullable=True),
        Column("age", Integer, nullable=True),
        Index("ix_child_code", "code"),
        UniqueConstraint("code", name="uq_child_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="CASCADE"),
        CheckConstraint("age > 0", name="ck_child_age"),
    )
    return m


def _replace_v2():
    m = MetaData()
    Table("parent", m, Column("id", Integer, primary_key=True))
    Table(
        "child", m,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("code", String(10), nullable=True),
        Column("alt", String(10), nullable=True),
        Column("age", Integer, nullable=True),
        Index("ix_child_code", "alt"),
        UniqueConstraint("alt", name="uq_child_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        CheckConstraint("age >= 0", name="ck_child_age"),
    )
    return m


def test_live_replace_named_index_and_constraints(live_db):
    from sqlmodel_sync.ir import canonical_expr

    dialect, engine, _ns = live_db
    sync_schema(engine, _replace_v1())
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO parent (id) VALUES (1)")
        conn.exec_driver_sql("INSERT INTO child (id, pid, code, alt, age) VALUES (1, 1, 'A', 'B', 5)")

    default_plan = sync_schema(engine, _replace_v2(), mode="plan")
    assert default_plan.plan.ops == []
    reasons = " ".join(s.reason for s in default_plan.skipped)
    assert "replace_named_indexes" in reasons
    assert "replace_named_constraints" in reasons

    policy = Policy(replace_named_indexes=True, replace_named_constraints=True)
    result = sync_schema(engine, _replace_v2(), policy=policy)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    kinds = sorted(op.kind for op in result.applied)
    assert kinds == ["ReplaceCheck", "ReplaceForeignKey", "ReplaceIndex", "ReplaceUnique"]

    insp = inspect(engine)
    idx = {i["name"]: i for i in insp.get_indexes("child")}
    assert idx["ix_child_code"]["column_names"] == ["alt"]
    assert any(u["name"] == "uq_child_code" and u["column_names"] == ["alt"] for u in insp.get_unique_constraints("child"))
    fks = {f["name"]: f for f in insp.get_foreign_keys("child")}
    assert fks["fk_child_pid"]["options"].get("ondelete") == "SET NULL"
    checks = {c["name"]: canonical_expr(c["sqltext"]) for c in insp.get_check_constraints("child")}
    assert checks["ck_child_age"] == "age >= 0"
    assert rows(engine, "SELECT id, pid, code, alt, age FROM child") == [(1, 1, "A", "B", 5)]
    assert_no_ops(sync_schema(engine, _replace_v2(), policy=policy), allow_notices=(dialect == "mysql"))


# ---------------------------------------------------------------------------
# PostgreSQL specific tests
# ---------------------------------------------------------------------------

def _pg_only(dialect):
    if dialect != "postgresql":
        pytest.skip("PostgreSQL only")


def _mysql_only(dialect):
    if dialect != "mysql":
        pytest.skip("MySQL only")


def test_live_pg_enum_add_value_and_not_valid_validation(live_db):
    dialect, engine, _ns = live_db
    _pg_only(dialect)
    from sqlalchemy.dialects.postgresql import ENUM

    m1 = MetaData()
    mood = ENUM("happy", "sad", name="mood_it")
    Table("mood_t", m1, Column("id", Integer, primary_key=True), Column("mood", mood, nullable=True))
    r1 = sync_schema(engine, m1)
    assert [op.kind for op in r1.applied][:2] == ["CreateEnum", "CreateTable"]
    assert scalar(engine, "SELECT COUNT(*) FROM pg_type WHERE typname = 'mood_it'") == 1

    m2 = MetaData()
    mood2 = ENUM("happy", "sad", "neutral", name="mood_it")
    Table(
        "mood_t", m2,
        Column("id", Integer, primary_key=True),
        Column("mood", mood2, nullable=True),
        Column("note", String(10), nullable=True),
    )
    r2 = sync_schema(engine, m2)
    assert sorted(op.kind for op in r2.applied) == ["AddColumn", "AddEnumValue"]
    labels = rows(engine, "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                          "WHERE t.typname = 'mood_it' ORDER BY e.enumsortorder")
    assert [r[0] for r in labels] == ["happy", "sad", "neutral"]
    assert_no_ops(sync_schema(engine, m2))

    # NOT VALID + VALIDATE CONSTRAINT
    base = MetaData()
    Table("parent", base, Column("id", Integer, primary_key=True))
    Table("child", base, Column("id", Integer, primary_key=True), Column("pid", Integer, nullable=True),
          Column("age", Integer, nullable=True))
    sync_schema(engine, base, include=["parent", "child"])
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO parent (id) VALUES (1)")
        conn.exec_driver_sql("INSERT INTO child (id, pid, age) VALUES (1, 1, 10)")

    with_constraints = MetaData()
    Table("parent", with_constraints, Column("id", Integer, primary_key=True))
    Table(
        "child", with_constraints,
        Column("id", Integer, primary_key=True), Column("pid", Integer, nullable=True),
        Column("age", Integer, nullable=True),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_v_pid"),
        CheckConstraint("age >= 0", name="ck_v_age"),
    )
    rv = sync_schema(engine, with_constraints, include=["parent", "child"],
                     policy=Policy(pg_validate_new_constraints=True))
    assert sorted(op.kind for op in rv.applied) == ["AddCheck", "AddForeignKey"]
    validated = dict(rows(engine, "SELECT conname, convalidated FROM pg_constraint "
                                  "WHERE conname IN ('fk_v_pid', 'ck_v_age')"))
    assert validated == {"fk_v_pid": True, "ck_v_age": True}

    with_more = MetaData()
    Table("parent", with_more, Column("id", Integer, primary_key=True))
    Table(
        "child", with_more,
        Column("id", Integer, primary_key=True), Column("pid", Integer, nullable=True),
        Column("age", Integer, nullable=True),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_v_pid"),
        CheckConstraint("age >= 0", name="ck_v_age"),
        CheckConstraint("age < 1000", name="ck_v_age2"),
    )
    rv2 = sync_schema(engine, with_more, include=["parent", "child"])  # default: NOT VALID
    assert [op.kind for op in rv2.applied] == ["AddCheck"]
    assert "NOT VALID" in rv2.applied[0].statements[0]
    convalidated = scalar(engine, "SELECT convalidated FROM pg_constraint WHERE conname = 'ck_v_age2'")
    assert convalidated is False
    with pytest.raises(SQLAlchemyError):
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO child (id, pid, age) VALUES (2, 1, 5000)")
    assert_no_ops(sync_schema(engine, with_more, include=["parent", "child"]))


def test_live_pg_concurrent_index_and_unique_constraint(live_db):
    dialect, engine, _ns = live_db
    _pg_only(dialect)
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer))
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, a, b) VALUES (1, 10, 100), (2, 20, 200)")

    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "a"), UniqueConstraint("b", name="uq_t_b"))
    policy = Policy(pg_create_index_concurrently=True, pg_create_unique_constraint_concurrently=True)
    result = sync_schema(engine, v2, policy=policy)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert sorted(op.kind for op in result.applied) == ["AddUnique", "CreateIndex"]
    idx_op = next(op for op in result.applied if op.kind == "CreateIndex")
    assert "CONCURRENTLY" in idx_op.statements[0]
    uq_op = next(op for op in result.applied if op.kind == "AddUnique")
    assert "CONCURRENTLY" in uq_op.statements[0] and "USING INDEX" in uq_op.statements[1]
    insp = inspect(engine)
    assert any(i["name"] == "ix_t_a" and i["column_names"] == ["a"] for i in insp.get_indexes("t"))
    assert any(u["name"] == "uq_t_b" and u["column_names"] == ["b"] for u in insp.get_unique_constraints("t"))
    assert_no_ops(sync_schema(engine, v2))


# ---------------------------------------------------------------------------
# MySQL specific tests
# ---------------------------------------------------------------------------

def test_live_mysql_modify_definition_comment_and_enum(live_db):
    dialect, engine, _ns = live_db
    _mysql_only(dialect)
    from sqlalchemy.dialects import mysql

    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("status", String(10), nullable=True),
        Column("note", String(50), nullable=True),
        Column("amount", Integer, nullable=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, status, note, amount) VALUES (1, 'old', NULL, 5)")

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("status", String(20), nullable=False, server_default=text("'x'"), comment="status col"),
        Column("note", String(50), nullable=True),
        Column("amount", Integer, nullable=False, server_default=text("0")),
        comment="tbl comment",
    )
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert sorted(op.kind for op in result.applied) == ["AlterColumn", "AlterColumn", "SetTableComment"]
    tcols = cols(engine, "t")
    assert tcols["status"]["type"].length == 20
    assert tcols["status"]["nullable"] is False
    assert tcols["status"].get("comment") == "status col"
    assert tcols["amount"]["nullable"] is False
    assert inspect(engine).get_table_comment("t")["text"] == "tbl comment"
    assert rows(engine, "SELECT id, status, note, amount FROM t") == [(1, "old", None, 5)]
    assert_no_ops(sync_schema(engine, v2), allow_notices=True)

    # MySQL inline ENUM must be idempotent under reflection
    e1 = MetaData()
    Table(
        "e", e1,
        Column("id", Integer, primary_key=True),
        Column("mood", mysql.ENUM("new", "done"), nullable=False, server_default=text("'new'")),
    )
    re1 = sync_schema(engine, e1, include=["e"])
    assert len(re1.blocked) == 0, [op.block_reason for op in re1.blocked]
    assert [op.kind for op in re1.applied] == ["CreateTable"]
    assert_no_ops(sync_schema(engine, e1, include=["e"]), allow_notices=True)


# ---------------------------------------------------------------------------
# Locking on both live dialects
# ---------------------------------------------------------------------------

def test_live_advisory_lock_skips_when_held(live_db):
    dialect, engine, _ns = live_db
    key = engine.url.render_as_string(hide_password=True) + "|"
    lock_conn = engine.connect()
    lock = MigrationLock(lock_conn, dialect, key=key, timeout=2.0)
    assert lock.acquire()
    try:
        m = MetaData()
        Table("lock_t", m, Column("id", Integer, primary_key=True))
        result = sync_schema(engine, m, policy=Policy(lock_timeout=0.2))
        assert result.lock_acquired is False
        assert result.plan.ops == [] and result.warnings
        assert "lock_t" not in inspect(engine).get_table_names()
    finally:
        lock.release()
        lock_conn.close()


def test_live_column_relax_drop_default_remove_comment(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("v", String(20), nullable=False, server_default=text("'x'"), comment="v comment"),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, v) VALUES (1, 'a')")

    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("v", String(20), nullable=True))
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert [op.kind for op in result.applied] == ["AlterColumn"]
    col = cols(engine, "t")["v"]
    assert col["nullable"] is True
    assert col["default"] is None
    assert (col.get("comment") or None) is None
    assert rows(engine, "SELECT id, v FROM t") == [(1, "a")]
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_nullable_tighten_blocked_by_nulls(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=True))
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, age) VALUES (1, NULL), (2, 20)")

    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=False))
    blocked = sync_schema(engine, v2)
    assert len(blocked.blocked) == 1
    assert "NULL" in blocked.blocked[0].block_reason
    assert blocked.blocked[0].block_sample is not None
    assert cols(engine, "t")["age"]["nullable"] is True
    assert rows(engine, "SELECT id, age FROM t ORDER BY id") == [(1, None), (2, 20)]

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE t SET age = 30 WHERE id = 1")
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0
    assert [op.kind for op in result.applied] == ["AlterColumn"]
    assert cols(engine, "t")["age"]["nullable"] is False
    assert rows(engine, "SELECT id, age FROM t ORDER BY id") == [(1, 30), (2, 20)]
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_integer_and_numeric_narrowing(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("big", BigInteger, nullable=True),
        Column("amount", Numeric(12, 2), nullable=True),
    )
    sync_schema(engine, v1)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t (id, big, amount) VALUES (1, 5000000000, 12345.67), (2, 5, 12.34)")

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("big", Integer, nullable=True),
        Column("amount", Numeric(5, 2), nullable=True),
    )
    default_plan = sync_schema(engine, v2, mode="plan")
    assert default_plan.plan.ops == []
    reasons = " ".join(s.reason for s in default_plan.skipped)
    assert reasons.count("allow_narrow") == 2

    blocked = sync_schema(engine, v2, policy=Policy(allow_narrow=True))
    assert len(blocked.blocked) == 2
    reasons = " ".join(op.block_reason for op in blocked.blocked)
    assert "integer range" in reasons and "NUMERIC(5, 2)" in reasons
    assert cols(engine, "t")["big"]["type"].compile(dialect=engine.dialect) == "BIGINT"
    assert cols(engine, "t")["amount"]["type"].precision == 12
    before = rows(engine, "SELECT id, big, amount FROM t ORDER BY id")
    assert before[0][0] == 1 and before[0][1] == 5000000000 and float(before[0][2]) == 12345.67

    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE t SET big = 5, amount = 123.45 WHERE id = 1")
    result = sync_schema(engine, v2, policy=Policy(allow_narrow=True))
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert len(result.applied) == 2
    tcols = cols(engine, "t")
    assert tcols["big"]["type"].compile(dialect=engine.dialect) == "INTEGER"
    assert tcols["amount"]["type"].precision == 5 and tcols["amount"]["type"].scale == 2
    data = rows(engine, "SELECT id, big, amount FROM t ORDER BY id")
    assert data[0][:2] == (1, 5) and float(data[0][2]) == 123.45
    assert data[1][:2] == (2, 5) and float(data[1][2]) == 12.34
    assert_no_ops(sync_schema(engine, v2, policy=Policy(allow_narrow=True)), allow_notices=(dialect == "mysql"))


# ---------------------------------------------------------------------------
# Async engine tests (PostgreSQL via psycopg async, MySQL via aiomysql)
# ---------------------------------------------------------------------------

def _run_async(coro):
    if os.name == "nt":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(coro)


@pytest.fixture(
    params=[
        pytest.param(("postgresql", "psycopg"), id="postgresql-psycopg"),
        pytest.param(("postgresql", "asyncpg"), id="postgresql-asyncpg"),
        pytest.param(("mysql", "aiomysql"), id="mysql-aiomysql"),
        pytest.param(("mysql", "asyncmy"), id="mysql-asyncmy"),
    ]
)
def live_async_db(request):
    from sqlalchemy.ext.asyncio import create_async_engine

    dialect, driver = request.param
    ns = "sqlmodel_sync_async_it_" + secrets.token_hex(4)
    if dialect == "postgresql":
        if not PG_DSN:
            pytest.skip("SQLMODEL_SYNC_TEST_PG_DSN not set")
        admin = create_engine(PG_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{ns}"')
        if driver == "psycopg":
            async_engine = create_async_engine(
                PG_DSN,
                pool_pre_ping=True,
                connect_args={"connect_timeout": 8, "options": f"-csearch_path={ns}"},
            )
        else:
            pytest.importorskip("asyncpg")
            async_url = make_url(PG_DSN).set(drivername="postgresql+asyncpg")
            async_engine = create_async_engine(
                async_url,
                pool_pre_ping=True,
                connect_args={"timeout": 8, "server_settings": {"search_path": ns}},
            )
        check_engine = create_engine(PG_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})

        @event.listens_for(check_engine, "connect")
        def _sp(dbapi_connection, _record):
            with dbapi_connection.cursor() as cur:
                cur.execute(f'SET search_path TO "{ns}"')
            dbapi_connection.commit()

        try:
            yield dialect, async_engine, check_engine
        finally:
            try:
                _run_async(async_engine.dispose())
            except Exception:
                pass
            check_engine.dispose()
            with admin.begin() as conn:
                conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{ns}" CASCADE')
            admin.dispose()
    else:
        if not MYSQL_DSN:
            pytest.skip("SQLMODEL_SYNC_TEST_MYSQL_DSN not set")
        pytest.importorskip(driver)
        admin = create_engine(MYSQL_DSN, pool_pre_ping=True, connect_args={"connect_timeout": 8})
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{ns}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        async_engine = create_async_engine(
            make_url(MYSQL_DSN).set(drivername=f"mysql+{driver}", database=ns), pool_pre_ping=True
        )
        check_engine = create_engine(admin.url.set(database=ns), pool_pre_ping=True)
        try:
            yield dialect, async_engine, check_engine
        finally:
            try:
                _run_async(async_engine.dispose())
            except Exception:
                pass
            check_engine.dispose()
            with admin.begin() as conn:
                conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{ns}`")
            admin.dispose()


def _async_v1():
    m = MetaData()
    Table("parent", m, Column("id", Integer, primary_key=True))
    Table(
        "child", m,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("v", String(50), nullable=True),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        UniqueConstraint("v", name="uq_child_v"),
        Index("ix_child_v", "v"),
    )
    return m


def _async_v2():
    m = MetaData()
    Table("parent", m, Column("id", Integer, primary_key=True))
    Table(
        "child", m,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("v", String(100), nullable=False, server_default=text("'x'"), comment="v comment"),
        Column("note", String(20), nullable=True),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        UniqueConstraint("v", name="uq_child_v"),
        Index("ix_child_v", "v"),
    )
    return m


def test_live_async_create_modify_block_idempotent(live_async_db):
    dialect, async_engine, check_engine = live_async_db
    v1, v2 = _async_v1(), _async_v2()
    v3 = MetaData()
    Table("parent", v3, Column("id", Integer, primary_key=True))
    Table(
        "child", v3,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, nullable=True),
        Column("v", String(100), nullable=False, server_default=text("'x'"), comment="v comment"),
        Column("note", String(20), nullable=True),
        Column("must", String(20), nullable=False),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        UniqueConstraint("v", name="uq_child_v"),
        Index("ix_child_v", "v"),
    )

    async def scenario():
        try:
            r1 = await async_sync_schema(async_engine, v1)
            assert len(r1.blocked) == 0
            expected_kinds = ["CreateIndex", "CreateTable", "CreateTable"]
            if dialect == "mysql":
                # MySQL defers new-table FKs until referenced tables/indexes exist
                expected_kinds = ["AddForeignKey", *expected_kinds]
            assert sorted(op.kind for op in r1.applied) == sorted(expected_kinds)
            assert r1.history_recorded is True
            insp = inspect(check_engine)
            assert {"parent", "child", "_sqlmodel_sync_log"} <= set(insp.get_table_names())
            assert scalar(check_engine, "SELECT COUNT(*) FROM _sqlmodel_sync_log") == 1

            async with async_engine.begin() as conn:
                await conn.execute(text("INSERT INTO parent (id) VALUES (1)"))
                await conn.execute(text("INSERT INTO child (id, pid, v) VALUES (1, 1, 'a')"))

            r2 = await async_sync_schema(async_engine, v1)
            assert_no_ops(r2, allow_notices=(dialect == "mysql"))

            r3 = await async_sync_schema(async_engine, v2)
            assert len(r3.blocked) == 0, [op.block_reason for op in r3.blocked]
            assert sorted(op.kind for op in r3.applied) == ["AddColumn", "AlterColumn"]
            tcols = cols(check_engine, "child")
            assert tcols["v"]["type"].length == 100
            assert tcols["v"]["nullable"] is False
            assert tcols["v"].get("comment") == "v comment"
            assert "note" in tcols
            assert rows(check_engine, "SELECT id, pid, v, note FROM child") == [(1, 1, "a", None)]

            r4 = await async_sync_schema(async_engine, v2)
            assert_no_ops(r4, allow_notices=(dialect == "mysql"))

            r5 = await async_sync_schema(async_engine, v3)
            assert len(r5.blocked) == 1
            assert "without a server_default" in r5.blocked[0].block_reason
            assert "must" not in cols(check_engine, "child")

            # async rebuild on SQLite is covered separately; here check history persisted
            assert scalar(check_engine, "SELECT COUNT(*) FROM _sqlmodel_sync_log") >= 2
        finally:
            await async_engine.dispose()

    _run_async(scenario())


def test_live_async_pg_concurrent_ddl(live_async_db):
    dialect, async_engine, check_engine = live_async_db
    if dialect != "postgresql":
        pytest.skip("PostgreSQL only")

    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer))
    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "a"), UniqueConstraint("b", name="uq_t_b"))
    policy = Policy(
        pg_create_index_concurrently=True,
        pg_create_unique_constraint_concurrently=True,
        verify_after_apply=True,
    )

    async def scenario():
        try:
            r1 = await async_sync_schema(async_engine, v1)
            assert [op.kind for op in r1.applied] == ["CreateTable"]
            async with async_engine.begin() as conn:
                await conn.execute(text("INSERT INTO t (id, a, b) VALUES (1, 10, 100), (2, 20, 200)"))
            r2 = await async_sync_schema(async_engine, v2, policy=policy)
            assert len(r2.blocked) == 0, [op.block_reason for op in r2.blocked]
            assert sorted(op.kind for op in r2.applied) == ["AddUnique", "CreateIndex"]
            idx_op = next(op for op in r2.applied if op.kind == "CreateIndex")
            assert "CONCURRENTLY" in idx_op.statements[0]
            assert r2.verification_plan is not None and r2.verification_plan.ops == []
            insp = inspect(check_engine)
            assert any(i["name"] == "ix_t_a" for i in insp.get_indexes("t"))
            assert any(u["name"] == "uq_t_b" for u in insp.get_unique_constraints("t"))
            r3 = await async_sync_schema(async_engine, v2)
            assert_no_ops(r3)
        finally:
            await async_engine.dispose()

    _run_async(scenario())


def test_live_time_defaults_and_updates(live_db):
    from sqlalchemy import DateTime, func

    dialect, engine, _ns = live_db

    def events_meta(extra_columns=()):
        m = MetaData()
        cols = [
            Column("id", Integer, primary_key=True),
            Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
            Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
        ]
        if dialect == "mysql":
            cols.append(
                Column(
                    "updated_db",
                    DateTime,
                    nullable=False,
                    server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
                )
            )
        cols.extend(extra_columns)
        Table("events", m, *cols)
        return m

    m1 = events_meta()
    result = sync_schema(engine, m1)
    assert len(result.blocked) == 0 and result.skipped == []
    tcols = cols(engine, "events")
    assert tcols["created_at"]["nullable"] is False and tcols["created_at"]["default"] is not None
    assert tcols["updated_at"]["nullable"] is False and tcols["updated_at"]["default"] is not None
    if dialect == "mysql":
        assert "on update current_timestamp" in str(tcols["updated_db"]["default"]).lower()
    # Python-side onupdate is metadata-only and must not cause any DDL drift
    assert m1.tables["events"].c.updated_at.onupdate is not None
    assert_no_ops(sync_schema(engine, m1), allow_notices=(dialect == "mysql"))

    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO events (id) VALUES (1)")
    row = rows(engine, "SELECT id, created_at, updated_at FROM events WHERE id = 1")
    assert len(row) == 1 and row[0][0] == 1
    assert row[0][1] is not None and row[0][2] is not None

    # Adding a NOT NULL time column with a server default works on a non-empty table
    m2 = events_meta((Column("added_at", DateTime(timezone=True), nullable=False, server_default=func.now()),))
    added = sync_schema(engine, m2)
    assert len(added.blocked) == 0, [op.block_reason for op in added.blocked]
    assert [op.kind for op in added.applied] == ["AddColumn"]
    assert "'added_at'" in str(added.to_sql()) or "added_at" in str(added.to_sql())
    added_row = rows(engine, "SELECT id, added_at FROM events WHERE id = 1")
    assert added_row[0][1] is not None
    assert_no_ops(sync_schema(engine, m2), allow_notices=(dialect == "mysql"))


def test_live_unnamed_check_in_list_is_idempotent(live_db):
    """Regression: unnamed CHECK with IN ('a','b') on MySQL/PostgreSQL.

    MySQL reflects string literals as _utf8mb4'a' and PostgreSQL reflects IN
    as = ANY (ARRAY[...::text]); both must still match the model definition so
    the second sync does not try to re-add the deterministic constraint name.
    """
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table(
        "auth_account_identity", v1,
        Column("id", Integer, primary_key=True),
        Column("identity_code", String(20), nullable=True),
    )
    sync_schema(engine, v1)

    v2 = MetaData()
    Table(
        "auth_account_identity", v2,
        Column("id", Integer, primary_key=True),
        Column("identity_code", String(20), nullable=True),
        CheckConstraint("identity_code IN ('admin', 'manager', 'expert')"),
    )
    added = sync_schema(engine, v2)
    assert len(added.blocked) == 0, [op.block_reason for op in added.blocked]
    assert added.skipped == []
    assert [op.kind for op in added.applied] == ["AddCheck"]

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO auth_account_identity (id, identity_code) VALUES (1, 'admin')"
        )
    with pytest.raises(SQLAlchemyError):
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO auth_account_identity (id, identity_code) VALUES (2, 'guest')"
            )

    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_add_column_with_comment(live_db):
    dialect, engine, _ns = live_db
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True))
    sync_schema(engine, v1)

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("note", String(40), nullable=True, comment="note v2"),
    )
    result = sync_schema(engine, v2)
    assert len(result.blocked) == 0, [op.block_reason for op in result.blocked]
    assert result.skipped == []
    assert [op.kind for op in result.applied] == ["AddColumn"]
    tcols = cols(engine, "t")
    assert tcols["note"].get("comment") == "note v2"
    assert_no_ops(sync_schema(engine, v2), allow_notices=(dialect == "mysql"))


def test_live_boolean_numeric_float_server_defaults_idempotent(live_db):
    from sqlalchemy import Boolean, Float, Numeric, false, true

    dialect, engine, _ns = live_db
    columns = [
        Column("id", Integer, primary_key=True),
        Column("b_true", Boolean, nullable=False, server_default=true()),
        Column("b_false", Boolean, nullable=False, server_default=false()),
        Column("num0", Numeric(12, 2), nullable=False, server_default=text("0")),
        Column("num1", Numeric(12, 2), nullable=False, server_default=text("1.50")),
        Column("flt", Float, nullable=False, server_default=text("1.5")),
        Column("txt_num", String(20), nullable=False, server_default=text("'123'")),
    ]
    if dialect == "mysql":
        from sqlalchemy.dialects import mysql as mysql_types

        columns.extend(
            [
                Column("year_val", mysql_types.YEAR(), nullable=True, server_default=text("2024")),
                Column("bit_val", mysql_types.BIT(4), nullable=True, server_default=text("b'0'")),
            ]
        )
    m = MetaData()
    Table("def_t", m, *columns)
    r1 = sync_schema(engine, m)
    assert len(r1.blocked) == 0 and r1.skipped == []
    assert [op.kind for op in r1.applied] == ["CreateTable"]
    # MySQL mirrors YEAR/BIT defaults as "'2024'" / "b'0'" (and SQLAlchemy
    # reflection omits BIT defaults) - this must still be idempotent.
    assert_no_ops(sync_schema(engine, m), allow_notices=(dialect == "mysql"))

    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO def_t (id) VALUES (1)")
    row = rows(
        engine,
        "SELECT b_true, b_false, num0, num1, flt, txt_num FROM def_t WHERE id = 1",
    )[0]
    assert bool(row[0]) is True and bool(row[1]) is False
    assert float(row[2]) == 0.0 and float(row[3]) == 1.5 and float(row[4]) == 1.5
    assert row[5] == "123"
    if dialect == "mysql":
        yb = rows(engine, "SELECT year_val, bit_val FROM def_t WHERE id = 1")[0]
        assert int(yb[0]) == 2024
        assert bytes(yb[1]) == b"\x00" or int(yb[1]) == 0


def test_live_expression_partial_desc_indexes_idempotent(live_db):
    from sqlalchemy import func

    dialect, engine, _ns = live_db
    m = MetaData()
    t = Table(
        "idx_t", m,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("active", Boolean, nullable=True),
    )
    Index("ix_idx_plain", t.c.name)
    Index("ix_idx_composite", t.c.name, t.c.active)
    Index("ix_idx_name_desc", t.c.name.desc())
    if dialect == "postgresql":
        Index("ix_idx_lower_name", func.lower(t.c.name))
        Index("ix_idx_lower_desc", func.lower(t.c.name).desc())
        Index("ix_idx_active_name", t.c.name, postgresql_where=(t.c.active.is_(True)))
        Index("ix_idx_include", t.c.name, postgresql_include=["active"])

    first = sync_schema(engine, m)
    assert len(first.blocked) == 0 and first.skipped == []
    assert [op.kind for op in first.applied].count("CreateTable") == 1
    assert len([op for op in first.applied if op.kind == "CreateIndex"]) == (7 if dialect == "postgresql" else 3)
    assert_no_ops(sync_schema(engine, m), allow_notices=(dialect == "mysql"))


def test_live_dialect_specific_types_idempotent(live_db):
    dialect, engine, _ns = live_db
    m = MetaData()
    if dialect == "postgresql":
        from sqlalchemy import DateTime, Double, Interval, LargeBinary, REAL, Time
        from sqlalchemy.dialects import postgresql as pg

        Table(
            "dialect_types", m,
            Column("id", Integer, primary_key=True),
            Column("j", pg.JSONB, nullable=True),
            Column("j_plain", pg.JSON(), nullable=True),
            Column("arr_i", pg.ARRAY(Integer), nullable=True),
            Column("arr_s", pg.ARRAY(String(20)), nullable=True),
            Column("inet", pg.INET, nullable=True),
            Column("cidr", pg.CIDR, nullable=True),
            Column("mac", pg.MACADDR, nullable=True),
            Column("tsv", pg.TSVECTOR, nullable=True),
            Column("uid", pg.UUID(as_uuid=True), nullable=True),
            Column("iv", Interval, nullable=True),
            Column("ttz", Time(timezone=True), nullable=True),
            Column("tstz", DateTime(timezone=True), nullable=True),
            Column("dbl", Double, nullable=True),
            Column("realv", REAL, nullable=True),
            Column("money", pg.MONEY, nullable=True),
            Column("bitv", pg.BIT(4), nullable=True),
            Column("varbit", pg.BIT(4, varying=True), nullable=True),
            Column("oid", pg.OID, nullable=True),
            Column("raw", LargeBinary, nullable=True),
        )
    else:
        from sqlalchemy import func
        from sqlalchemy.dialects import mysql as my

        Table(
            "dialect_types", m,
            Column("id", Integer, primary_key=True),
            Column("tiny", my.TINYINT, nullable=True),
            Column("tiny_u", my.TINYINT(unsigned=True), nullable=True),
            Column("med", my.MEDIUMINT, nullable=True),
            Column("med_u", my.MEDIUMINT(unsigned=True), nullable=True),
            Column("big_u", my.BIGINT(unsigned=True), nullable=True),
            Column("flt", my.FLOAT, nullable=True, server_default=text("1.5")),
            Column("flt_p", my.FLOAT(precision=24), nullable=True),
            Column("dbl", my.DOUBLE, nullable=True),
            Column("dbl_ms", my.DOUBLE(precision=10, scale=2), nullable=True),
            Column("dec", my.DECIMAL(12, 2), nullable=True, server_default=text("0")),
            Column("yearv", my.YEAR, nullable=True, server_default=text("2024")),
            Column("bitv", my.BIT(4), nullable=True, server_default=text("b'0'")),
            Column("bin", my.BINARY(16), nullable=True),
            Column("varbin", my.VARBINARY(32), nullable=True),
            Column("tinyblob", my.TINYBLOB, nullable=True),
            Column("medblob", my.MEDIUMBLOB, nullable=True),
            Column("longblob", my.LONGBLOB, nullable=True),
            Column("tinytext", my.TINYTEXT, nullable=True),
            Column("medtext", my.MEDIUMTEXT, nullable=True),
            Column("longtext", my.LONGTEXT, nullable=True),
            Column("jsonv", my.JSON, nullable=True),
            Column("setv", my.SET("a", "b"), nullable=True, server_default=text("'a'")),
            Column("enumv", my.ENUM("a", "b"), nullable=True, server_default=text("'a'")),
            Column("dt6", my.DATETIME(fsp=6), nullable=True, server_default=text("CURRENT_TIMESTAMP(6)")),
            Column(
                "ts6", my.TIMESTAMP(fsp=6), nullable=True,
                server_default=text("CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)"),
            ),
            Column("tm6", my.TIME(fsp=6), nullable=True),
            Column("b", Boolean, nullable=True),
            # MySQL expression defaults require parentheses in DDL; the model
            # writes a normal expression and our renderer must add them.
            Column("expr_uuid", String(36), nullable=True, server_default=func.uuid()),
            Column("expr_calc", Integer, nullable=True, server_default=text("(1 + 2)")),
        )

    first = sync_schema(engine, m)
    assert len(first.blocked) == 0, [op.block_reason for op in first.blocked]
    assert first.skipped == []
    assert [op.kind for op in first.applied] == ["CreateTable"]
    assert_no_ops(sync_schema(engine, m), allow_notices=(dialect == "mysql"))


def test_live_fk_to_unique_index_fresh_and_half_migrated(live_db):
    dialect, engine, _ns = live_db

    def make_meta(parent: str, child: str) -> MetaData:
        m = MetaData()
        t = Table(
            parent, m,
            Column("id", String(36), primary_key=True),
            Column("code", String(50), nullable=False),
        )
        Index(f"ix_{parent}_code", t.c.code, unique=True)
        Table(
            child, m,
            Column("id", String(36), primary_key=True),
            Column("parent_code", String(50), ForeignKey(f"{parent}.code")),
        )
        return m

    # --- fresh database: parent unique index is a separate CreateIndexOp ---
    fresh = make_meta("fk_parent", "fk_child")
    first = sync_schema(engine, fresh)
    assert len(first.blocked) == 0 and first.skipped == [], [s.describe() for s in first.skipped]
    assert [op.kind for op in first.applied].count("CreateTable") == 2
    insp = inspect(engine)
    assert any(i["name"] == "ix_fk_parent_code" and i["unique"] for i in insp.get_indexes("fk_parent"))
    assert any(
        f["referred_table"] == "fk_parent" and f["referred_columns"] == ["code"]
        for f in insp.get_foreign_keys("fk_child")
    )
    assert_no_ops(sync_schema(engine, fresh), allow_notices=(dialect == "mysql"))

    # --- half-migrated: parent table exists but its unique index is missing ---
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE fk_half_parent (id VARCHAR(36) PRIMARY KEY, code VARCHAR(50) NOT NULL)"
        )
    half = make_meta("fk_half_parent", "fk_half_child")
    include = ["fk_half_parent", "fk_half_child"]
    retry = sync_schema(engine, half, include=include)
    assert len(retry.blocked) == 0 and retry.skipped == [], [s.describe() for s in retry.skipped]
    assert any(op.kind == "CreateIndex" for op in retry.applied)
    assert any(op.kind == "AddForeignKey" for op in retry.applied)
    insp = inspect(engine)
    assert any(
        i["name"] == "ix_fk_half_parent_code" and i["unique"]
        for i in insp.get_indexes("fk_half_parent")
    )
    assert any(
        f["referred_table"] == "fk_half_parent" and f["referred_columns"] == ["code"]
        for f in insp.get_foreign_keys("fk_half_child")
    )
    assert_no_ops(
        sync_schema(engine, half, include=include),
        allow_notices=(dialect == "mysql"),
    )
