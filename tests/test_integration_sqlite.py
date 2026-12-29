import asyncio
import os
from typing import List, Optional

import pytest
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    inspect,
    insert,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, Relationship, SQLModel

from sqlmodel_sync import Policy, async_sync_schema, sync_schema
from sqlmodel_sync.locking import MigrationLock


# ---------------------------------------------------------------------------
# SQLModel models exercising relationships, indexes, unique keys, FKs, checks
# ---------------------------------------------------------------------------

class SyncTeam(SQLModel, table=True):
    __tablename__ = "sync_team"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True, max_length=50)
    members: List["SyncHero"] = Relationship(back_populates="team")


class SyncHeroTagLink(SQLModel, table=True):
    __tablename__ = "sync_hero_tag_link"
    hero_id: Optional[int] = Field(default=None, foreign_key="sync_hero.id", primary_key=True)
    tag_id: Optional[int] = Field(default=None, foreign_key="sync_tag.id", primary_key=True)


class SyncTag(SQLModel, table=True):
    __tablename__ = "sync_tag"
    id: Optional[int] = Field(default=None, primary_key=True)
    label: str = Field(index=True, max_length=30)
    heroes: List["SyncHero"] = Relationship(back_populates="tags", link_model=SyncHeroTagLink)


class SyncHero(SQLModel, table=True):
    __tablename__ = "sync_hero"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, max_length=50)
    age: Optional[int] = Field(default=None)
    team_id: Optional[int] = Field(default=None, foreign_key="sync_team.id", ondelete="SET NULL")
    team: Optional["SyncTeam"] = Relationship(back_populates="members")
    tags: List["SyncTag"] = Relationship(back_populates="heroes", link_model=SyncHeroTagLink)
    __table_args__ = (CheckConstraint("age IS NULL OR age >= 0", name="ck_sync_hero_age"),)


for _m in (SyncTeam, SyncTag, SyncHero, SyncHeroTagLink):
    try:
        _m.model_rebuild()
    except Exception:
        pass

SYNC_MODELS = [SyncTeam, SyncHero, SyncTag, SyncHeroTagLink]


def table_names(engine):
    return set(inspect(engine).get_table_names())


def columns(engine, table):
    return {c["name"]: c for c in inspect(engine).get_columns(table)}


def scalar(engine, sql, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def rows(engine, sql, **params):
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql), params).all()]


# ---------------------------------------------------------------------------
# End-to-end tests
# ---------------------------------------------------------------------------

def test_full_sqlmodel_relationships_created_and_idempotent(sqlite_engine):
    result = sync_schema(sqlite_engine, models=SYNC_MODELS)
    assert result.ok and not result.blocked
    assert len(result.applied) >= 4
    kinds = [op.kind for op in result.applied]
    assert kinds.count("CreateTable") == 4
    assert "CreateIndex" in kinds

    names = table_names(sqlite_engine)
    assert {"sync_team", "sync_hero", "sync_tag", "sync_hero_tag_link"} <= names
    assert "_sqlmodel_sync_log" in names

    team_cols = columns(sqlite_engine, "sync_team")
    assert team_cols["name"]["type"].length == 50 and team_cols["name"]["nullable"] is False

    insp = inspect(sqlite_engine)
    team_idx = {i["name"]: i for i in insp.get_indexes("sync_team")}
    assert team_idx["ix_sync_team_name"]["unique"] == 1
    assert "ix_sync_hero_name" in {i["name"] for i in insp.get_indexes("sync_hero")}

    hero_fks = insp.get_foreign_keys("sync_hero")
    assert len(hero_fks) == 1
    assert hero_fks[0]["constrained_columns"] == ["team_id"]
    assert hero_fks[0]["referred_table"] == "sync_team"
    assert hero_fks[0]["options"].get("ondelete") == "SET NULL"

    link_pk = insp.get_pk_constraint("sync_hero_tag_link")["constrained_columns"]
    assert link_pk == ["hero_id", "tag_id"]
    link_fks = insp.get_foreign_keys("sync_hero_tag_link")
    assert {fk["referred_table"] for fk in link_fks} == {"sync_hero", "sync_tag"}

    hero_checks = insp.get_check_constraints("sync_hero")
    assert any(c["name"] == "ck_sync_hero_age" for c in hero_checks)

    # constraints actually enforced
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO sync_team (id, name) VALUES (1, 'alpha')"))
        conn.execute(text("INSERT INTO sync_hero (id, name, age, team_id) VALUES (1, 'h1', 20, 1)"))
        conn.execute(text("INSERT INTO sync_tag (id, label) VALUES (1, 't1')"))
        conn.execute(text("INSERT INTO sync_hero_tag_link (hero_id, tag_id) VALUES (1, 1)"))
    with pytest.raises(IntegrityError):
        with sqlite_engine.begin() as conn:
            conn.execute(text("INSERT INTO sync_team (id, name) VALUES (2, 'alpha')"))
    with pytest.raises(IntegrityError):
        with sqlite_engine.begin() as conn:
            conn.execute(text("INSERT INTO sync_hero (id, name, age) VALUES (2, 'bad', -1)"))

    second = sync_schema(sqlite_engine, models=SYNC_MODELS)
    assert second.plan.ops == [] and second.skipped == [] and second.notices == []
    assert scalar(sqlite_engine, "SELECT COUNT(*) FROM _sqlmodel_sync_log") == 1


def test_create_all_database_needs_no_changes(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'createall.db'}")
    m = MetaData()
    Table("parent", m, Column("id", Integer, primary_key=True), Column("name", String(30), nullable=False))
    Table(
        "child", m,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer, ForeignKey("parent.id", ondelete="CASCADE"), index=True),
        Column("email", String(100), unique=True),
        Column("slug", String(20), index=True),
        CheckConstraint("length(slug) > 0", name="ck_child_slug"),
    )
    m.create_all(engine)
    result = sync_schema(engine, m, mode="plan")
    assert result.plan.ops == []
    assert result.skipped == []
    assert result.notices == []
    engine.dispose()


def test_add_column_not_null_without_default_is_blocked_then_backfilled(sqlite_engine):
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("name", String(50), nullable=False))
    assert sync_schema(sqlite_engine, v1).ok
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, name) VALUES (1, 'a')"))

    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("age", Integer, nullable=True),
        Column("note", String(20), nullable=False),
    )
    result = sync_schema(sqlite_engine, v2)
    assert len(result.blocked) == 1
    assert "without a server_default" in result.blocked[0].block_reason
    assert any(op.kind == "AddColumn" and op.column.name == "age" for op in result.applied)
    assert "note" not in columns(sqlite_engine, "t")
    assert rows(sqlite_engine, "SELECT id, name, age FROM t") == [(1, "a", None)]
    assert "100" not in str(result.to_sql())

    # on_blocked="raise" refuses to apply anything when a precheck fails
    v2b = MetaData()
    Table("t", v2b, Column("id", Integer, primary_key=True), Column("name", String(50), nullable=False),
          Column("age", Integer, nullable=True), Column("note", String(20), nullable=False))
    from sqlmodel_sync import SyncBlockedError
    with pytest.raises(SyncBlockedError):
        sync_schema(sqlite_engine, v2b, on_blocked="raise")

    v3 = MetaData()
    Table(
        "t", v3,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("age", Integer, nullable=True),
        Column("note", String(20), nullable=False, server_default=text("'pending'")),
    )
    result = sync_schema(sqlite_engine, v3)
    assert len(result.applied) == 1
    assert rows(sqlite_engine, "SELECT id, name, note FROM t") == [(1, "a", "pending")]
    cols = columns(sqlite_engine, "t")
    assert cols["note"]["nullable"] is False
    assert sync_schema(sqlite_engine, v3).plan.ops == []


def test_nullability_and_default_modification_with_sqlite_rebuild(sqlite_engine):
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True),
          Column("age", Integer, nullable=True), Column("score", Integer, nullable=True))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, age, score) VALUES (1, 30, 5), (2, 40, 6)"))

    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True),
          Column("age", Integer, nullable=False), Column("score", Integer, nullable=True, server_default=text("0")))

    # SQLite cannot ALTER COLUMN; without opt-in it is reported, never silently dropped.
    dry = sync_schema(sqlite_engine, v2, mode="plan")
    assert dry.plan.ops == []
    assert any("sqlite_rebuild_tables" in s.reason for s in dry.skipped)

    result = sync_schema(sqlite_engine, v2, policy=Policy(sqlite_rebuild_tables=True))
    assert len(result.applied) == 1 and result.applied[0].kind == "RebuildTable"
    assert rows(sqlite_engine, "SELECT id, age, score FROM t ORDER BY id") == [(1, 30, 5), (2, 40, 6)]
    cols = columns(sqlite_engine, "t")
    assert cols["age"]["nullable"] is False
    assert cols["score"]["default"] == "0"
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, age) VALUES (3, 50)"))
    assert scalar(sqlite_engine, "SELECT score FROM t WHERE id = 3") == 0
    second = sync_schema(sqlite_engine, v2, policy=Policy(sqlite_rebuild_tables=True))
    assert second.plan.ops == [] and second.skipped == []


def test_rebuild_tighten_not_null_blocked_when_nulls_exist(sqlite_engine):
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=True))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, age) VALUES (1, NULL), (2, 20)"))
    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=False))
    result = sync_schema(sqlite_engine, v2, policy=Policy(sqlite_rebuild_tables=True))
    assert len(result.blocked) == 1 and "NULL" in result.blocked[0].block_reason
    assert result.blocked[0].block_sample is not None
    assert "(1, None)" in result.blocked[0].block_sample
    assert columns(sqlite_engine, "t")["age"]["nullable"] is True
    assert rows(sqlite_engine, "SELECT id, age FROM t ORDER BY id") == [(1, None), (2, 20)]


def test_narrowing_and_cross_family_cast_prechecks(sqlite_engine):
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True),
          Column("code", String(100)), Column("num", Text))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, code, num) VALUES (1, 'short', '12'), (2, 'this-is-far-too-long', '34')"))

    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True),
          Column("code", String(10)), Column("num", Integer))

    default_plan = sync_schema(sqlite_engine, v2, mode="plan")
    assert default_plan.plan.ops == []
    reasons = " ".join(s.reason for s in default_plan.skipped)
    assert "allow_narrow" in reasons and "allow_cast" in reasons

    # allow_narrow but not allow_cast: only the code column triggers a rebuild,
    # whose length precheck fails because row 2 is too long.
    result = sync_schema(
        sqlite_engine, v2,
        policy=Policy(allow_narrow=True, sqlite_rebuild_tables=True),
    )
    assert len(result.blocked) == 1
    assert "exceed length 10" in result.blocked[0].block_reason
    assert columns(sqlite_engine, "t")["code"]["type"].length == 100
    assert any(s.table == "t" and "allow_cast" in s.reason for s in result.skipped)

    # fix the data and allow the lossless TEXT -> INTEGER conversion too
    with sqlite_engine.begin() as conn:
        conn.execute(text("UPDATE t SET code = 'longenough' WHERE id = 2"))
    result = sync_schema(
        sqlite_engine, v2,
        policy=Policy(allow_narrow=True, allow_cast=True, sqlite_rebuild_tables=True),
    )
    assert len(result.applied) == 1 and result.applied[0].kind == "RebuildTable"
    assert columns(sqlite_engine, "t")["code"]["type"].length == 10
    assert str(columns(sqlite_engine, "t")["num"]["type"]).upper() == "INTEGER"
    assert rows(sqlite_engine, "SELECT id, code, num, typeof(num) FROM t ORDER BY id") == [
        (1, "short", 12, "integer"),
        (2, "longenough", 34, "integer"),
    ]
    second = sync_schema(
        sqlite_engine, v2,
        policy=Policy(allow_narrow=True, allow_cast=True, sqlite_rebuild_tables=True),
    )
    assert second.plan.ops == [] and second.skipped == []


def test_cross_family_cast_blocked_when_values_would_change(sqlite_engine):
    v1 = MetaData()
    Table("t2", v1, Column("id", Integer, primary_key=True), Column("raw", Text))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t2 (id, raw) VALUES (1, '12'), (2, 'abc')"))
    v2 = MetaData()
    Table("t2", v2, Column("id", Integer, primary_key=True), Column("raw", Integer))
    result = sync_schema(
        sqlite_engine, v2,
        policy=Policy(allow_cast=True, sqlite_rebuild_tables=True),
    )
    assert len(result.blocked) == 1
    assert "not lossless" in result.blocked[0].block_reason
    assert rows(sqlite_engine, "SELECT id, raw FROM t2 ORDER BY id") == [(1, "12"), (2, "abc")]
    assert str(columns(sqlite_engine, "t2")["raw"]["type"]).upper() == "TEXT"


def test_unique_fk_check_added_with_rebuild_and_prechecks(sqlite_engine):
    v1 = MetaData()
    Table("parent", v1, Column("id", Integer, primary_key=True))
    Table("child", v1, Column("id", Integer, primary_key=True), Column("pid", Integer),
          Column("email", String(50)), Column("age", Integer))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO parent (id) VALUES (1)"))
        conn.execute(text(
            "INSERT INTO child (id, pid, email, age) VALUES (1, 999, 'dup', -5), (2, 999, 'dup', -5)"
        ))

    v2 = MetaData()
    Table("parent", v2, Column("id", Integer, primary_key=True))
    Table(
        "child", v2,
        Column("id", Integer, primary_key=True), Column("pid", Integer),
        Column("email", String(50)), Column("age", Integer),
        UniqueConstraint("email", name="uq_child_email"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_pid", ondelete="SET NULL"),
        CheckConstraint("age >= 0", name="ck_child_age"),
    )
    policy = Policy(sqlite_rebuild_tables=True)
    result = sync_schema(sqlite_engine, v2, policy=policy)
    assert len(result.blocked) == 1
    reason = result.blocked[0].block_reason
    assert "duplicate" in reason or "NULL" in reason or "violate" in reason
    assert inspect(sqlite_engine).get_unique_constraints("child") == []
    assert rows(sqlite_engine, "SELECT COUNT(*) FROM child") == [(2,)]

    with sqlite_engine.begin() as conn:
        conn.execute(text("UPDATE child SET pid = 1, email = 'u' || id, age = 10"))
    result = sync_schema(sqlite_engine, v2, policy=policy)
    assert len(result.applied) == 1 and result.applied[0].kind == "RebuildTable"
    insp = inspect(sqlite_engine)
    uqs = insp.get_unique_constraints("child")
    assert any(u["column_names"] == ["email"] for u in uqs)
    fks = insp.get_foreign_keys("child")
    assert any(f["referred_table"] == "parent" and f["options"].get("ondelete") == "SET NULL" for f in fks)
    checks = insp.get_check_constraints("child")
    assert any(c["sqltext"].strip() == "age >= 0" for c in checks)
    assert rows(sqlite_engine, "SELECT id, pid, email, age FROM child ORDER BY id") == [
        (1, 1, "u1", 10), (2, 1, "u2", 10)
    ]
    assert sync_schema(sqlite_engine, v2, policy=policy).plan.ops == []


def test_rename_table_and_column_preserves_data(sqlite_engine):
    v1 = MetaData()
    Table("users", v1, Column("id", Integer, primary_key=True), Column("old_name", String(20)))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, old_name) VALUES (1, 'alice'), (2, 'bob')"))

    v2 = MetaData()
    Table(
        "accounts", v2,
        Column("id", Integer, primary_key=True),
        Column("name", String(20), info={"sync": {"renamed_from": "old_name"}}),
        info={"sync": {"renamed_from": "users"}},
    )
    result = sync_schema(sqlite_engine, v2)
    kinds = [op.kind for op in result.applied]
    assert "RenameTable" in kinds and "RenameColumn" in kinds
    assert result.skipped == []
    assert "users" not in table_names(sqlite_engine) and "accounts" in table_names(sqlite_engine)
    assert rows(sqlite_engine, "SELECT id, name FROM accounts ORDER BY id") == [(1, "alice"), (2, "bob")]
    second = sync_schema(sqlite_engine, v2)
    assert second.plan.ops == [] and second.skipped == []


def test_rename_column_combined_with_type_widen_rebuild(sqlite_engine):
    v1 = MetaData()
    Table("people", v1, Column("id", Integer, primary_key=True), Column("old_email", String(50)))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO people (id, old_email) VALUES (1, 'a@example.com')"))
    v2 = MetaData()
    Table("people", v2, Column("id", Integer, primary_key=True),
          Column("email", String(120), info={"sync": {"renamed_from": "old_email"}}))
    result = sync_schema(sqlite_engine, v2, policy=Policy(sqlite_rebuild_tables=True))
    kinds = [op.kind for op in result.applied]
    assert kinds == ["RenameColumn", "RebuildTable"]
    assert columns(sqlite_engine, "people")["email"]["type"].length == 120
    assert rows(sqlite_engine, "SELECT id, email FROM people") == [(1, "a@example.com")]
    assert sync_schema(sqlite_engine, v2, policy=Policy(sqlite_rebuild_tables=True)).plan.ops == []


def test_extra_database_objects_are_reported_but_never_dropped(sqlite_engine):
    with sqlite_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE extra_parent (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, a VARCHAR(10), legacy VARCHAR(10), "
            "CONSTRAINT uq_extra UNIQUE (a), "
            "CONSTRAINT ck_extra CHECK (length(a) > 0), "
            "CONSTRAINT fk_extra FOREIGN KEY (a) REFERENCES extra_parent (id))"
        )
        conn.exec_driver_sql("CREATE INDEX ix_extra ON t (legacy)")
        conn.exec_driver_sql("INSERT INTO extra_parent (id) VALUES (1)")
        conn.exec_driver_sql("INSERT INTO t (id, a, legacy) VALUES (1, 'x', 'keep-me')")
        conn.exec_driver_sql("INSERT INTO extra_parent (id) VALUES (2)")

    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("a", String(10), nullable=True))
    result = sync_schema(sqlite_engine, desired)
    assert result.plan.ops == []
    skipped = "\n".join(s.describe() for s in result.skipped)
    assert "column legacy" in skipped
    assert "index ix_extra" in skipped
    assert "unique constraint uq_extra" in skipped
    assert "check constraint ck_extra" in skipped
    assert "foreign key ('a',)" in skipped
    assert "table extra_parent" in skipped
    assert all(s.level.code == "D" for s in result.skipped)
    insp = inspect(sqlite_engine)
    assert "legacy" in columns(sqlite_engine, "t")
    assert any(i["name"] == "ix_extra" for i in insp.get_indexes("t"))
    assert any(u["name"] == "uq_extra" for u in insp.get_unique_constraints("t"))
    assert any(c["name"] == "ck_extra" for c in insp.get_check_constraints("t"))
    assert any(f["name"] == "fk_extra" for f in insp.get_foreign_keys("t"))
    assert rows(sqlite_engine, "SELECT id, a, legacy FROM t") == [(1, "x", "keep-me")]


def test_cyclic_and_self_referential_foreign_keys(sqlite_engine):
    desired = MetaData()
    Table("node_a", desired, Column("id", Integer, primary_key=True), Column("b_id", Integer))
    Table("node_b", desired, Column("id", Integer, primary_key=True), Column("a_id", Integer))
    desired.tables["node_a"].append_constraint(ForeignKeyConstraint(["b_id"], ["node_b.id"], name="fk_a_b"))
    desired.tables["node_b"].append_constraint(ForeignKeyConstraint(["a_id"], ["node_a.id"], name="fk_b_a"))
    Table("tree", desired, Column("id", Integer, primary_key=True),
          Column("parent_id", Integer, ForeignKey("tree.id")))
    result = sync_schema(sqlite_engine, desired)
    assert len([op for op in result.applied if op.kind == "CreateTable"]) == 3
    assert result.blocked == []
    insp = inspect(sqlite_engine)
    assert [fk["referred_table"] for fk in insp.get_foreign_keys("node_a")] == ["node_b"]
    assert [fk["referred_table"] for fk in insp.get_foreign_keys("node_b")] == ["node_a"]
    assert [fk["referred_table"] for fk in insp.get_foreign_keys("tree")] == ["tree"]
    assert sync_schema(sqlite_engine, desired).plan.ops == []


def test_check_mode_and_verify_and_history(sqlite_engine):
    m = MetaData()
    Table("h", m, Column("id", Integer, primary_key=True), Column("name", String(20)))
    check = sync_schema(sqlite_engine, m, mode="check")
    assert check.needs_attention and check.applied == []
    assert "h" not in table_names(sqlite_engine)

    policy = Policy(verify_after_apply=True)
    result = sync_schema(sqlite_engine, m, policy=policy)
    assert result.verification_plan is not None
    assert result.verification_plan.ops == [] and result.verification_plan.skipped == []
    assert result.history_recorded is True
    log = rows(sqlite_engine, "SELECT plan_hash, desired_hash, applied_ops, dialect FROM _sqlmodel_sync_log")
    assert len(log) == 1
    assert log[0][0] and log[0][1] == result.plan.desired_hash
    assert "CREATE TABLE h" in log[0][2] and log[0][3] == "sqlite"

    again = sync_schema(sqlite_engine, m, policy=policy)
    assert again.plan.ops == [] and again.skipped == [] and again.notices == []
    assert again.history_recorded is False
    assert scalar(sqlite_engine, "SELECT COUNT(*) FROM _sqlmodel_sync_log") == 1
    assert not sync_schema(sqlite_engine, m, mode="check").needs_attention


def test_async_sync_schema(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    m = MetaData()
    Table("async_t", m, Column("id", Integer, primary_key=True), Column("name", String(20), nullable=False))

    async def run():
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")
        try:
            r1 = await async_sync_schema(eng, m)
            assert [op.kind for op in r1.applied] == ["CreateTable"]
            r2 = await async_sync_schema(eng, m)
            assert r2.plan.ops == [] and r2.skipped == []
        finally:
            await eng.dispose()

    asyncio.run(run())


def test_lock_unavailable_returns_without_touching_schema(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'locked.db'}")
    lock_conn = engine.connect()
    lock = MigrationLock(lock_conn, "sqlite", key="test", timeout=1.0)
    assert lock.acquire()
    try:
        m = MetaData()
        Table("locked_t", m, Column("id", Integer, primary_key=True))
        result = sync_schema(engine, m, policy=Policy(lock_timeout=0.15))
        assert result.lock_acquired is False
        assert result.plan.ops == [] and result.warnings
        assert "locked_t" not in table_names(engine)
    finally:
        lock.release()
        lock_conn.close()
        engine.dispose()



def test_expensive_rebuild_blocked_until_allowed(sqlite_engine):
    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=True))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, age) VALUES (1, 10), (2, 20)"))
    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("age", Integer, nullable=False))
    result = sync_schema(
        sqlite_engine, v2,
        policy=Policy(sqlite_rebuild_tables=True, max_rows_for_rewrite=1),
    )
    assert len(result.blocked) == 1
    assert "allow_expensive" in result.blocked[0].block_reason
    assert columns(sqlite_engine, "t")["age"]["nullable"] is True

    result = sync_schema(
        sqlite_engine, v2,
        policy=Policy(sqlite_rebuild_tables=True, max_rows_for_rewrite=1, allow_expensive=True),
    )
    assert len(result.applied) == 1
    assert columns(sqlite_engine, "t")["age"]["nullable"] is False


def test_relax_extra_constraints_with_rebuild(sqlite_engine):
    with sqlite_engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, a VARCHAR(10), pid INTEGER, "
            "CONSTRAINT uq_extra UNIQUE (a), "
            "CONSTRAINT ck_extra CHECK (length(a) > 0), "
            "CONSTRAINT fk_extra FOREIGN KEY (pid) REFERENCES parent (id))"
        )
        conn.exec_driver_sql("INSERT INTO parent (id) VALUES (1)")
        conn.exec_driver_sql("INSERT INTO t (id, a, pid) VALUES (1, 'x', 1)")
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True),
          Column("a", String(10)), Column("pid", Integer))
    # default: constraints are reported and kept
    plain = sync_schema(sqlite_engine, desired, mode="plan")
    assert any(x.level.code == "D" and "uq_extra" in x.change for x in plain.skipped)
    # opt-in relax without rebuild is still not possible on SQLite
    blocked = sync_schema(sqlite_engine, desired, policy=Policy(allow_relax_constraints=True))
    assert any("sqlite_rebuild_tables" in x.reason for x in blocked.skipped)
    assert inspect(sqlite_engine).get_unique_constraints("t")

    relaxed = sync_schema(
        sqlite_engine, desired,
        policy=Policy(allow_relax_constraints=True, sqlite_rebuild_tables=True),
    )
    assert len(relaxed.applied) == 1 and relaxed.applied[0].kind == "RebuildTable"
    insp = inspect(sqlite_engine)
    assert insp.get_unique_constraints("t") == []
    assert insp.get_check_constraints("t") == []
    assert insp.get_foreign_keys("t") == []
    assert rows(sqlite_engine, "SELECT id, a, pid FROM t") == [(1, "x", 1)]
    again = sync_schema(
        sqlite_engine, desired,
        policy=Policy(allow_relax_constraints=True, sqlite_rebuild_tables=True),
    )
    assert again.plan.ops == []
    # the unrelated extra table is still never dropped
    assert any(x.level.code == "D" and "parent" in x.change for x in again.skipped)


def test_expression_and_partial_indexes_are_idempotent_on_sqlite(sqlite_engine):
    from sqlalchemy import func

    v1 = MetaData()
    t = Table("t", v1, Column("id", Integer, primary_key=True), Column("name", String(50)),
              Column("active", Integer))
    Index("ix_t_lower_name", func.lower(t.c.name))
    Index("ix_t_active_name", t.c.name, sqlite_where=text("active = 1"))
    result = sync_schema(sqlite_engine, v1)
    assert any(op.kind == "CreateIndex" for op in result.applied)
    with sqlite_engine.connect() as conn:
        names = {
            r[0] for r in conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='t' AND sql IS NOT NULL"
            ))
        }
    assert {"ix_t_lower_name", "ix_t_active_name"} <= names
    second = sync_schema(sqlite_engine, v1)
    assert second.plan.ops == [] and second.skipped == []

    # Add another expression index to the existing table
    v2 = MetaData()
    t2 = Table("t", v2, Column("id", Integer, primary_key=True), Column("name", String(50)),
               Column("active", Integer))
    Index("ix_t_lower_name", func.lower(t2.c.name))
    Index("ix_t_active_name", t.c.name, sqlite_where=text("active = 1"))
    Index("ix_t_lower_active", func.lower(t2.c.name), sqlite_where=text("active = 1"))
    third = sync_schema(sqlite_engine, v2)
    assert [op.kind for op in third.applied] == ["CreateIndex"]
    assert sync_schema(sqlite_engine, v2).plan.ops == []


def test_numeric_precision_narrowing_precheck(sqlite_engine):
    from sqlalchemy import Numeric

    v1 = MetaData()
    Table("t", v1, Column("id", Integer, primary_key=True), Column("amount", Numeric(12, 2)))
    sync_schema(sqlite_engine, v1)
    with sqlite_engine.begin() as conn:
        conn.execute(text("INSERT INTO t (id, amount) VALUES (1, 12345.67), (2, 12.34)"))
    v2 = MetaData()
    Table("t", v2, Column("id", Integer, primary_key=True), Column("amount", Numeric(5, 2)))
    policy = Policy(allow_narrow=True, sqlite_rebuild_tables=True)
    result = sync_schema(sqlite_engine, v2, policy=policy)
    assert len(result.blocked) == 1
    assert "NUMERIC(5, 2)" in result.blocked[0].block_reason
    with sqlite_engine.begin() as conn:
        conn.execute(text("UPDATE t SET amount = 123.45 WHERE id = 1"))
    result = sync_schema(sqlite_engine, v2, policy=policy)
    assert len(result.applied) == 1 and result.applied[0].kind == "RebuildTable"
    assert rows(sqlite_engine, "SELECT id, amount FROM t ORDER BY id") == [(1, 123.45), (2, 12.34)]
    assert sync_schema(sqlite_engine, v2, policy=policy).plan.ops == []


def test_async_sqlite_rebuild_and_blocked(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine

    v1 = MetaData()
    Table(
        "t", v1,
        Column("id", Integer, primary_key=True),
        Column("age", Integer, nullable=True),
        Column("note", String(20), nullable=True),
    )
    v2 = MetaData()
    Table(
        "t", v2,
        Column("id", Integer, primary_key=True),
        Column("age", Integer, nullable=False),
        Column("note", String(20), nullable=False, server_default=text("'pending'")),
    )
    v3 = MetaData()
    Table(
        "t", v3,
        Column("id", Integer, primary_key=True),
        Column("age", Integer, nullable=False),
        Column("note", String(20), nullable=False, server_default=text("'pending'")),
        Column("must", String(10), nullable=False),
    )

    async def run():
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async_rebuild.db'}")
        try:
            r1 = await async_sync_schema(eng, v1)
            assert [op.kind for op in r1.applied] == ["CreateTable"]
            async with eng.begin() as conn:
                await conn.execute(text("INSERT INTO t (id, age, note) VALUES (1, 30, 'n')"))

            r2 = await async_sync_schema(eng, v2, policy=Policy(sqlite_rebuild_tables=True))
            assert len(r2.blocked) == 0, [op.block_reason for op in r2.blocked]
            assert [op.kind for op in r2.applied] == ["RebuildTable"]
            async with eng.connect() as conn:
                tcols = await conn.run_sync(lambda sc: {c["name"]: c for c in inspect(sc).get_columns("t")})
                data = (await conn.execute(text("SELECT id, age, note FROM t"))).all()
            assert tcols["age"]["nullable"] is False
            assert tcols["note"]["nullable"] is False and tcols["note"]["default"] == "'pending'"
            # Existing row keeps its value; the default only applies to new rows.
            assert [tuple(r) for r in data] == [(1, 30, "n")]
            async with eng.begin() as conn:
                await conn.execute(text("INSERT INTO t (id, age) VALUES (2, 40)"))
            async with eng.connect() as conn:
                data2 = [tuple(r) for r in (await conn.execute(text("SELECT id, age, note FROM t ORDER BY id"))).all()]
            assert data2 == [(1, 30, "n"), (2, 40, "pending")]

            r3 = await async_sync_schema(eng, v2, policy=Policy(sqlite_rebuild_tables=True))
            assert r3.plan.ops == [] and r3.skipped == []

            blocked = await async_sync_schema(eng, v3, policy=Policy(sqlite_rebuild_tables=True))
            assert len(blocked.blocked) == 1
            assert "without a server_default" in blocked.blocked[0].block_reason
            async with eng.connect() as conn:
                names = await conn.run_sync(lambda sc: [c["name"] for c in inspect(sc).get_columns("t")])
            assert "must" not in names
        finally:
            await eng.dispose()

    asyncio.run(run())
