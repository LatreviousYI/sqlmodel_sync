from dataclasses import replace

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
    text,
)
from sqlalchemy.dialects import mysql, postgresql

from sqlmodel_sync.dialect import get_dialect
from sqlmodel_sync.diff import diff_schema, schema_fingerprint
from sqlmodel_sync.guard import DDLGuardError, guard_plan, guard_statement
from sqlmodel_sync.ir import EnumIR, IndexIR, SchemaIR
from sqlmodel_sync.ops import (
    AddCheckOp,
    AddColumnOp,
    AddForeignKeyOp,
    AddUniqueOp,
    AlterColumnOp,
    CreateIndexOp,
    CreateTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
    RenameColumnOp,
    RenameTableOp,
)
from sqlmodel_sync.planner import finalize_plan
from sqlmodel_sync.policy import Policy
from sqlmodel_sync.desired import from_metadata

PG = postgresql.dialect()
MY = mysql.dialect()


def build(actual_meta, desired_meta, sa_dialect=PG, policy=None):
    pol = policy or Policy()
    dialect = get_dialect(sa_dialect)
    desired = from_metadata(desired_meta, sa_dialect)
    actual = from_metadata(actual_meta, sa_dialect)
    plan = diff_schema(desired, actual, dialect, pol)
    finalize_plan(plan, dialect, pol)
    guard_plan(plan)
    return plan


def kinds(plan):
    return [type(op) for op in plan.ops]


def test_additive_ops_for_new_and_existing_tables():
    actual = MetaData()
    Table("user", actual, Column("id", Integer, primary_key=True), Column("name", String(50), nullable=False))

    desired = MetaData()
    Table(
        "user", desired,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False, index=True),
        Column("email", String(100), unique=True),
        Column("age", Integer, nullable=True),
        CheckConstraint("age >= 0", name="ck_user_age"),
    )
    Table(
        "order", desired,
        Column("id", Integer, primary_key=True),
        Column("user_id", Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False),
    )
    plan = build(actual, desired)
    ks = kinds(plan)
    assert CreateTableOp in ks
    assert AddColumnOp in ks
    assert CreateIndexOp in ks
    assert AddUniqueOp in ks
    assert AddCheckOp in ks
    order_create = next(op for op in plan.ops if isinstance(op, CreateTableOp) and op.table.name == "order")
    assert "FOREIGN KEY" in "\n".join(order_create.statements)
    assert any(isinstance(op, AddColumnOp) and op.column.name == "age" for op in plan.ops)


def test_removals_are_only_reported_never_executed():
    actual = MetaData()
    Table(
        "t", actual,
        Column("id", Integer, primary_key=True),
        Column("dropped", String(10)),
        Column("renamed_away", String(10)),
        UniqueConstraint("renamed_away", name="uq_extra"),
        CheckConstraint("id > 0", name="ck_extra"),
        Index("ix_extra", "dropped"),
    )
    Table("old_table", actual, Column("id", Integer, primary_key=True))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True))

    plan = build(actual, desired)
    assert plan.ops == []
    text_skipped = "\n".join(s.describe() for s in plan.skipped)
    assert "column dropped" in text_skipped
    assert "column renamed_away" in text_skipped
    assert "index ix_extra" in text_skipped
    assert "unique constraint uq_extra" in text_skipped
    assert "check constraint ck_extra" in text_skipped
    assert "table old_table" in text_skipped
    assert all(s.level.code == "D" for s in plan.skipped)


def test_type_change_levels_and_policy():
    actual_m = MetaData()
    Table("t", actual_m, Column("id", Integer, primary_key=True), Column("v", String(50)))
    wide_m = MetaData()
    Table("t", wide_m, Column("id", Integer, primary_key=True), Column("v", String(100)))
    narrow_m = MetaData()
    Table("t", narrow_m, Column("id", Integer, primary_key=True), Column("v", String(20)))
    cast_m = MetaData()
    Table("t", cast_m, Column("id", Integer, primary_key=True), Column("v", Integer))

    plan = build(actual_m, wide_m)
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert op.changes == ("type",) and op.type_kind == "widen"

    plan = build(actual_m, narrow_m)
    assert not any(isinstance(o, AlterColumnOp) for o in plan.ops)
    assert any("allow_narrow" in s.reason for s in plan.skipped)

    plan = build(actual_m, narrow_m, policy=Policy(allow_narrow=True))
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert op.type_kind == "narrow"
    assert any("USING" in stmt for stmt in op.statements)

    plan = build(actual_m, cast_m)
    assert not any(isinstance(o, AlterColumnOp) for o in plan.ops)
    assert any("allow_cast" in s.reason for s in plan.skipped)

    plan = build(actual_m, cast_m, policy=Policy(allow_cast=True))
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert op.type_kind == "cast"
    assert any("USING" in stmt for stmt in op.statements)

    plan = build(actual_m, wide_m, policy=Policy(allow_widen=False))
    assert not any(isinstance(o, AlterColumnOp) for o in plan.ops)


def test_nullability_default_and_comment_changes(pg_meta_pair=None):
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("v", String(20), nullable=True))
    desired = MetaData()
    Table(
        "t", desired,
        Column("id", Integer, primary_key=True),
        Column("v", String(20), nullable=False, server_default=text("'x'"), comment="hello"),
    )
    plan = build(actual, desired)
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert set(op.changes) == {"nullable_tighten", "set_default", "comment"}
    joined = "\n".join(op.statements)
    assert "SET NOT NULL" in joined
    assert "SET DEFAULT 'x'" in joined
    assert "COMMENT ON COLUMN" in joined

    # Reverse direction: relax + drop default + remove comment
    plan = build(desired, actual)
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert set(op.changes) == {"nullable_relax", "drop_default", "comment"}
    joined = "\n".join(op.statements)
    assert "DROP NOT NULL" in joined
    assert "DROP DEFAULT" in joined
    assert "IS NULL" in joined


def test_rename_table_and_column_are_explicit_declarations():
    actual = MetaData()
    old_t = Table("old_users", actual, Column("id", Integer, primary_key=True), Column("old_name", String(20)))
    desired = MetaData()
    desired_t = Table(
        "users", desired,
        Column("id", Integer, primary_key=True),
        Column("name", String(20), info={"sync": {"renamed_from": "old_name"}}),
        info={"sync": {"renamed_from": "old_users"}},
    )
    plan = build(actual, desired)
    ks = [type(op) for op in plan.ops]
    assert RenameTableOp in ks
    assert RenameColumnOp in ks
    assert CreateTableOp not in ks
    assert AddColumnOp not in ks
    assert not any(s.level.code == "D" and ("old_users" in s.change or "old_name" in s.change) for s in plan.skipped)

    # Without declaration: additive only (new table/column added, old ones reported)
    actual2 = MetaData()
    Table("users", actual2, Column("id", Integer, primary_key=True), Column("old_name", String(20)))
    desired2 = MetaData()
    Table("users", desired2, Column("id", Integer, primary_key=True), Column("name", String(20)))
    plan = build(actual2, desired2)
    assert any(isinstance(o, AddColumnOp) and o.column.name == "name" for o in plan.ops)
    assert any("column old_name" in s.change for s in plan.skipped)
    assert not any(isinstance(o, RenameColumnOp) for o in plan.ops)


def test_named_index_replacement_policy():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "a"))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "b"))
    plan = build(actual, desired)
    assert not any(isinstance(o, ReplaceIndexOp) for o in plan.ops)
    assert any("replace_named_indexes" in s.reason for s in plan.skipped)

    plan = build(actual, desired, policy=Policy(replace_named_indexes=True))
    op = next(o for o in plan.ops if isinstance(o, ReplaceIndexOp))
    joined = "\n".join(op.statements)
    assert "DROP INDEX ix_t_a" in joined and "CREATE INDEX ix_t_a" in joined
    assert not any("index ix_t_a" in s.change for s in plan.skipped)


def test_named_constraint_replacement_policy():
    actual = MetaData()
    parent = Table("parent", actual, Column("id", Integer, primary_key=True))
    Table(
        "t", actual,
        Column("id", Integer, primary_key=True),
        Column("a", Integer), Column("b", Integer), Column("pid", Integer),
        UniqueConstraint("a", name="uq_t_a"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_t_parent", ondelete="CASCADE"),
        CheckConstraint("a > 0", name="ck_t_a"),
    )
    desired = MetaData()
    parent2 = Table("parent", desired, Column("id", Integer, primary_key=True))
    Table(
        "t", desired,
        Column("id", Integer, primary_key=True),
        Column("a", Integer), Column("b", Integer), Column("pid", Integer),
        UniqueConstraint("b", name="uq_t_a"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_t_parent", ondelete="SET NULL"),
        CheckConstraint("a >= 0", name="ck_t_a"),
    )
    plan = build(actual, desired)
    assert not any(isinstance(o, (ReplaceUniqueOp, ReplaceForeignKeyOp, ReplaceCheckOp)) for o in plan.ops)
    reasons = " ".join(s.reason for s in plan.skipped)
    assert reasons.count("replace_named_constraints") >= 3

    plan = build(actual, desired, policy=Policy(replace_named_constraints=True))
    ks = [type(o) for o in plan.ops]
    assert ReplaceUniqueOp in ks and ReplaceForeignKeyOp in ks and ReplaceCheckOp in ks
    fk_op = next(o for o in plan.ops if isinstance(o, ReplaceForeignKeyOp))
    joined = "\n".join(fk_op.statements)
    assert "DROP CONSTRAINT fk_t_parent" in joined
    assert "ON DELETE SET NULL" in joined


def test_new_tables_topological_order_and_cycle_deferral():
    actual = MetaData()
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table("child", desired, Column("id", Integer, primary_key=True),
          Column("pid", Integer, ForeignKey("parent.id")))
    Table("node_a", desired, Column("id", Integer, primary_key=True), Column("b_id", Integer))
    Table("node_b", desired, Column("id", Integer, primary_key=True), Column("a_id", Integer))
    desired.tables["node_a"].append_constraint(ForeignKeyConstraint(["b_id"], ["node_b.id"], name="fk_a_b"))
    desired.tables["node_b"].append_constraint(ForeignKeyConstraint(["a_id"], ["node_a.id"], name="fk_b_a"))
    # self reference stays inline
    Table("tree", desired, Column("id", Integer, primary_key=True),
          Column("parent_id", Integer, ForeignKey("tree.id")))

    plan = build(actual, desired)
    creates = [op.table.name for op in plan.ops if isinstance(op, CreateTableOp)]
    assert creates.index("parent") < creates.index("child")
    assert creates.index("parent") < creates.index("tree")
    a_op = next(op for op in plan.ops if isinstance(op, CreateTableOp) and op.table.name == "node_a")
    assert a_op.skip_foreign_keys  # b_id -> node_b deferred
    assert "fk_a_b" not in "\n".join(a_op.statements)
    deferred = [op for op in plan.ops if isinstance(op, AddForeignKeyOp)]
    assert {op.table_name for op in deferred} == {"node_a", "node_b"}
    tree_op = next(op for op in plan.ops if isinstance(op, CreateTableOp) and op.table.name == "tree")
    assert "REFERENCES tree (id)" in "\n".join(tree_op.statements)


def test_pg_enum_create_add_value_and_removed_values():
    from sqlalchemy.dialects.postgresql import ENUM

    actual = MetaData()
    t1 = Table("t", actual, Column("id", Integer, primary_key=True), Column("mood", ENUM("a", "c", name="mood")))
    desired = MetaData()
    t2 = Table("t", desired, Column("id", Integer, primary_key=True), Column("mood", ENUM("c", "a", "b", name="mood")))
    actual_ir = from_metadata(actual, PG)
    desired_ir = from_metadata(desired, PG)
    plan = diff_schema(desired_ir, actual_ir, get_dialect(PG), Policy())
    finalize_plan(plan, get_dialect(PG), Policy())
    from sqlmodel_sync.ops import AddEnumValueOp, CreateEnumOp
    assert any(isinstance(o, AddEnumValueOp) and o.value == "b" for o in plan.ops)
    assert any(n.kind == "enum_order" for n in plan.notices)

    # Removing an enum value is destructive -> reported, never executed
    actual2 = MetaData()
    Table("t", actual2, Column("id", Integer, primary_key=True), Column("mood", ENUM("a", "b", "old", name="mood")))
    desired2 = MetaData()
    Table("t", desired2, Column("id", Integer, primary_key=True), Column("mood", ENUM("a", "b", name="mood")))
    plan2 = diff_schema(from_metadata(desired2, PG), from_metadata(actual2, PG), get_dialect(PG), Policy())
    finalize_plan(plan2, get_dialect(PG), Policy())
    assert any(s.level.code == "D" and "'old'" in s.change for s in plan2.skipped)

    # brand-new enum type -> CREATE TYPE first
    empty_actual = MetaData()
    plan = build(empty_actual, desired)
    assert isinstance(plan.ops[0], CreateEnumOp)
    assert any(isinstance(o, CreateTableOp) for o in plan.ops)
    create = next(o for o in plan.ops if isinstance(o, CreateTableOp))
    assert "mood" in "\n".join(create.statements)


def test_mysql_partial_index_is_skipped():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("a", Integer))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("a", Integer),
          Index("ix_part", "a", sqlite_where=text("a IS NOT NULL")))
    ir_d = from_metadata(desired, PG)
    t = ir_d.tables["t"]
    t = replace(t, indexes=(replace(t.indexes[0], where="a IS NOT NULL"),))
    ir_d = SchemaIR(tables={"t": t}, enums={})
    ir_a = from_metadata(actual, PG)
    plan = diff_schema(ir_d, ir_a, get_dialect(MY), Policy())
    finalize_plan(plan, get_dialect(MY), Policy())
    assert not any(isinstance(o, CreateIndexOp) for o in plan.ops)
    assert any("partial indexes" in s.reason for s in plan.skipped)


def test_guard_blocks_dangerous_statements():
    op = AddColumnOp(table_name="t", column=None)
    for bad in ("ALTER TABLE t DROP COLUMN x", "DROP TABLE t", "TRUNCATE TABLE t", "DELETE FROM t",
                "DROP INDEX ix", "ALTER TABLE t CHANGE COLUMN a b INT"):
        with pytest.raises(DDLGuardError):
            guard_statement(bad, op)

    op2 = AlterColumnOp(table_name="t")
    guard_statement("ALTER TABLE t ALTER COLUMN c DROP DEFAULT", op2)
    guard_statement("ALTER TABLE t ALTER COLUMN c DROP NOT NULL", op2)
    guard_statement("ALTER TABLE t ALTER COLUMN c TYPE VARCHAR(10)", op2)

    op3 = ReplaceIndexOp(table_name="t")
    guard_statement("DROP INDEX ix ON t", op3)
    with pytest.raises(DDLGuardError):
        guard_statement("DROP TABLE t", op3)


def test_fingerprint():
    m1 = MetaData()
    Table("t", m1, Column("id", Integer, primary_key=True))
    m2 = MetaData()
    Table("t", m2, Column("id", Integer, primary_key=True))
    m3 = MetaData()
    Table("t", m3, Column("id", Integer, primary_key=True), Column("x", String(10)))
    a = from_metadata(m1, PG)
    b = from_metadata(m2, PG)
    c = from_metadata(m3, PG)
    assert schema_fingerprint(a) == schema_fingerprint(b)
    assert schema_fingerprint(a) != schema_fingerprint(c)


def test_pg_concurrent_unique_constraint_policy():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("code", String(10)))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("code", String(10)),
          UniqueConstraint("code", name="uq_t_code"))
    plan = build(actual, desired, policy=Policy(pg_create_unique_constraint_concurrently=True))
    op = next(o for o in plan.ops if isinstance(o, AddUniqueOp))
    assert op.nontransactional is True
    assert op.statements[0] == "CREATE UNIQUE INDEX CONCURRENTLY uq_t_code ON t (code)"
    assert op.statements[1] == "ALTER TABLE t ADD CONSTRAINT uq_t_code UNIQUE USING INDEX uq_t_code"
    guard_plan(plan)


def test_relax_named_constraints_policy():
    from sqlmodel_sync.ops import DropCheckOp, DropForeignKeyOp, DropUniqueOp

    actual = MetaData()
    Table("parent", actual, Column("id", Integer, primary_key=True))
    Table(
        "t", actual,
        Column("id", Integer, primary_key=True), Column("pid", Integer), Column("code", String(10)), Column("age", Integer),
        UniqueConstraint("code", name="uq_t_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_t_parent"),
        CheckConstraint("age > 0", name="ck_t_age"),
    )
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table("t", desired, Column("id", Integer, primary_key=True), Column("pid", Integer),
          Column("code", String(10)), Column("age", Integer))
    plan = build(actual, desired)
    assert any(isinstance(o, DropUniqueOp) for o in plan.ops) is False
    assert len([x for x in plan.skipped if x.level.code == "D"]) == 3

    plan = build(actual, desired, policy=Policy(allow_relax_constraints=True))
    kinds = [type(o) for o in plan.ops]
    assert DropUniqueOp in kinds and DropForeignKeyOp in kinds and DropCheckOp in kinds
    guard_plan(plan)
    # FK must be dropped before the unique constraint it may depend on
    assert kinds.index(DropForeignKeyOp) < kinds.index(DropUniqueOp)
    sql = "\n".join(stmt for op in plan.ops for stmt in op.statements)
    assert "DROP CONSTRAINT fk_t_parent" in sql
    assert "DROP CONSTRAINT uq_t_code" in sql
    assert "DROP CONSTRAINT ck_t_age" in sql


def test_expensive_rewrite_policy_attaches_row_count_precheck():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("v", String(50)))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("v", String(100)))
    plan = build(actual, desired, policy=Policy(max_rows_for_rewrite=100))
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert any("allow_expensive" in pc.description for pc in op.prechecks)
    assert any("COUNT(*) > 100" in pc.sql for pc in op.prechecks)

    plan = build(actual, desired, policy=Policy(max_rows_for_rewrite=100, allow_expensive=True))
    op = next(o for o in plan.ops if isinstance(o, AlterColumnOp))
    assert not any("allow_expensive" in pc.description for pc in op.prechecks)


def test_python_side_time_defaults_are_not_ddl():
    from datetime import datetime, timezone

    from sqlalchemy import DateTime, func

    actual = MetaData()
    desired_python = MetaData()
    Table(
        "t", desired_python,
        Column("id", Integer, primary_key=True),
        Column(
            "created_at", DateTime(timezone=True), nullable=False,
            default=lambda: datetime.now(timezone.utc),
            onupdate=lambda: datetime.now(timezone.utc),
        ),
    )
    ir = from_metadata(desired_python, PG)
    created = ir.tables["t"].column("created_at")
    assert created.default is None
    plan = build(actual, desired_python)
    create = next(op for op in plan.ops if isinstance(op, CreateTableOp))
    sql = "\n".join(create.statements)
    assert "DEFAULT" not in sql
    assert created.type.family == "datetime" and created.type.timezone is True

    desired_server = MetaData()
    Table(
        "t", desired_server,
        Column("id", Integer, primary_key=True),
        Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
        Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
    )
    ir2 = from_metadata(desired_server, PG)
    assert ir2.tables["t"].column("created_at").default == "current_timestamp"
    assert ir2.tables["t"].column("updated_at").default == "current_timestamp"
    plan2 = build(actual, desired_server)
    create2 = next(op for op in plan2.ops if isinstance(op, CreateTableOp))
    sql2 = "\n".join(create2.statements)
    assert sql2.count("DEFAULT current_timestamp") == 2
    assert "on update" not in sql2.lower()


def test_mysql_duplicate_check_constraint_name_is_already_exists():
    from sqlalchemy.exc import OperationalError

    from sqlmodel_sync.executor import _is_already_exists

    orig = Exception(3822, "Duplicate check constraint name 'ck_x'")
    exc = OperationalError("ALTER TABLE t ADD CONSTRAINT ck_x CHECK (x > 0)", {}, orig)
    assert _is_already_exists(exc) is True


def test_index_signature_sort_and_cast_normalisation():
    from sqlmodel_sync.ir import IndexIR

    col = IndexIR(name="ix", elements=("name",), element_is_column=(True,))
    desc = IndexIR(name="ix", elements=("name DESC",), element_is_column=(False,))
    asc = IndexIR(name="ix", elements=("name ASC",), element_is_column=(False,))

    # explicit ASC is the default direction even on PostgreSQL
    assert col.signature() == asc.signature()
    # PostgreSQL preserves DESC direction (reflection provides column_sorting)
    assert col.signature() != desc.signature()
    # MySQL / SQLite reflection cannot report direction -> ignore DESC there
    desc_my = IndexIR(name="ix", elements=("name DESC",), element_is_column=(False,), ignore_sort=True)
    assert desc_my.signature() == col.signature()

    # PostgreSQL reflects lower(name) as lower(name::text); canonicalise casts
    expr_a = IndexIR(name="ix", elements=("lower(name::text)",), element_is_column=(False,))
    expr_b = IndexIR(name="ix", elements=("lower(name)",), element_is_column=(False,))
    assert expr_a.signature() == expr_b.signature()
