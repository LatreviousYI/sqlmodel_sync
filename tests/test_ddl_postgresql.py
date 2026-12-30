from sqlalchemy import (
    CheckConstraint,
    Column,
    Double,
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
from sqlalchemy.dialects import postgresql

from sqlmodel_sync.desired import from_metadata
from sqlmodel_sync.dialect import get_dialect
from sqlmodel_sync.diff import diff_schema
from sqlmodel_sync.ops import (
    AddCheckOp,
    AddColumnOp,
    AddForeignKeyOp,
    AddUniqueOp,
    AlterColumnOp,
    CreateIndexOp,
    CreateTableOp,
    RenameColumnOp,
    RenameTableOp,
    ReplaceForeignKeyOp,
)
from sqlmodel_sync.planner import finalize_plan
from sqlmodel_sync.policy import Policy

PG = postgresql.dialect()


def build(actual_meta: MetaData, desired_meta: MetaData, policy=None):
    pol = policy or Policy()
    dialect = get_dialect(PG)
    desired = from_metadata(desired_meta, PG)
    actual = from_metadata(actual_meta, PG)
    plan = diff_schema(desired, actual, dialect, pol)
    finalize_plan(plan, dialect, pol)
    return plan


def test_pg_create_table_ddl_features():
    actual = MetaData()
    desired = MetaData()
    Table(
        "team", desired,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("code", String(10), nullable=False),
        UniqueConstraint("code", name="uq_team_code"),
        CheckConstraint("length(name) > 0", name="ck_team_name"),
        comment="team table",
    )
    Table(
        "hero", desired,
        Column("id", Integer, primary_key=True),
        Column("team_id", Integer, ForeignKey("team.id", ondelete="CASCADE"), nullable=False),
        comment="hero table",
    )
    Table(
        "hero_tag", desired,
        Column("id", Integer, primary_key=True),
        Column("hero_id", Integer, ForeignKey("hero.id")),
        Column("tag", String(20), index=True),
    )
    plan = build(actual, desired)
    team = next(op for op in plan.ops if isinstance(op, CreateTableOp) and op.table.name == "team")
    sql = "\n".join(team.statements)
    assert "id SERIAL NOT NULL" in sql
    assert "PRIMARY KEY (id)" in sql
    assert "CONSTRAINT uq_team_code UNIQUE (code)" in sql
    assert "CONSTRAINT ck_team_name CHECK (length(name) > 0)" in sql
    assert "COMMENT ON TABLE team IS 'team table'" in sql
    hero = next(op for op in plan.ops if isinstance(op, CreateTableOp) and op.table.name == "hero")
    assert "FOREIGN KEY (team_id) REFERENCES team (id) ON DELETE CASCADE" in "\n".join(hero.statements)
    creates = [op.table.name for op in plan.ops if isinstance(op, CreateTableOp)]
    assert creates.index("team") < creates.index("hero")
    idx_ops = [op for op in plan.ops if isinstance(op, CreateIndexOp)]
    assert any("CREATE INDEX ix_hero_tag_tag ON hero_tag (tag)" in "\n".join(o.statements) for o in idx_ops)


def test_pg_add_index_unique_fk_check_and_not_valid():
    actual = MetaData()
    Table("parent", actual, Column("id", Integer, primary_key=True))
    Table("child", actual, Column("id", Integer, primary_key=True), Column("pid", Integer),
          Column("code", String(10)), Column("age", Integer), Column("name", String(20)))
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table(
        "child", desired,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer),
        Column("code", String(10)),
        Column("age", Integer),
        Column("name", String(20), index=True),
        UniqueConstraint("code", name="uq_child_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], ondelete="SET NULL"),
        CheckConstraint("age >= 0", name="ck_child_age"),
    )
    plan = build(actual, desired, policy=Policy(pg_validate_new_constraints=True))
    fk = next(op for op in plan.ops if isinstance(op, AddForeignKeyOp))
    assert "ADD CONSTRAINT fk_child_pid_parent" in fk.statements[0]
    assert fk.statements[0].endswith("NOT VALID")
    assert any("VALIDATE CONSTRAINT fk_child_pid_parent" in s for s in fk.statements)
    uq = next(op for op in plan.ops if isinstance(op, AddUniqueOp))
    assert "ADD CONSTRAINT uq_child_code UNIQUE (code)" in uq.statements[0]
    ck = next(op for op in plan.ops if isinstance(op, AddCheckOp))
    assert "ADD CONSTRAINT ck_child_age CHECK (age >= 0) NOT VALID" in ck.statements[0]
    idx = next(op for op in plan.ops if isinstance(op, CreateIndexOp))
    assert "CREATE INDEX ix_child_name ON child (name)" in idx.statements[0]

    plan = build(
        actual, desired,
        policy=Policy(pg_create_index_concurrently=True, pg_add_constraint_not_valid=False),
    )
    idx = next(op for op in plan.ops if isinstance(op, CreateIndexOp))
    assert idx.nontransactional is True
    assert "CREATE INDEX CONCURRENTLY ix_child_name" in idx.statements[0]
    fk = next(op for op in plan.ops if isinstance(op, AddForeignKeyOp))
    assert "NOT VALID" not in fk.statements[0]


def test_pg_alter_column_statements():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True),
          Column("v", String(50), nullable=False, server_default=text("'x'")))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True),
          Column("v", String(100), nullable=False, server_default=text("'x'")))
    plan = build(actual, desired)
    op = next(op for op in plan.ops if isinstance(op, AlterColumnOp))
    joined = "\n".join(op.statements)
    lines = op.statements
    # default must be dropped before TYPE and restored afterwards
    assert "DROP DEFAULT" in lines[0]
    assert "ALTER COLUMN v TYPE VARCHAR(100)" in lines[1]
    assert "SET DEFAULT 'x'" in lines[2]
    assert "NOT NULL" not in joined

    # explicit USING expression from policy.casts
    actual2 = MetaData()
    Table("t2", actual2, Column("id", Integer, primary_key=True), Column("v", Text))
    desired2 = MetaData()
    Table("t2", desired2, Column("id", Integer, primary_key=True), Column("v", Integer))
    plan = build(actual2, desired2, policy=Policy(allow_cast=True, casts={"t2.v": "v::integer"}))
    op = next(op for op in plan.ops if isinstance(op, AlterColumnOp))
    assert any("USING v::integer" in s for s in op.statements)


def test_pg_rename_and_add_column():
    actual = MetaData()
    Table("old", actual, Column("id", Integer, primary_key=True), Column("old_col", String(10)))
    desired = MetaData()
    Table(
        "new", desired,
        Column("id", Integer, primary_key=True),
        Column("new_col", String(10), info={"sync": {"renamed_from": "old_col"}}),
        Column("phone", String(20), nullable=False, server_default=text("'n/a'")),
        info={"sync": {"renamed_from": "old"}},
    )
    plan = build(actual, desired)
    rt = next(op for op in plan.ops if isinstance(op, RenameTableOp))
    assert rt.statements[0].replace('"', "") == "ALTER TABLE old RENAME TO new"
    rc = next(op for op in plan.ops if isinstance(op, RenameColumnOp))
    assert rc.statements[0].replace('"', "") == "ALTER TABLE new RENAME COLUMN old_col TO new_col"
    add = next(op for op in plan.ops if isinstance(op, AddColumnOp))
    assert add.statements[0].replace('"', "") == "ALTER TABLE new ADD COLUMN phone VARCHAR(20) NOT NULL DEFAULT 'n/a'"
    order = [type(op) for op in plan.ops]
    assert order.index(RenameTableOp) < order.index(RenameColumnOp) < order.index(AddColumnOp)


def test_pg_replace_fk():
    actual = MetaData()
    Table("parent", actual, Column("id", Integer, primary_key=True))
    Table("child", actual, Column("id", Integer, primary_key=True), Column("pid", Integer),
          ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_parent", ondelete="CASCADE"))
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table("child", desired, Column("id", Integer, primary_key=True), Column("pid", Integer),
          ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_parent", ondelete="SET NULL"))
    plan = build(actual, desired, policy=Policy(replace_named_constraints=True))
    op = next(op for op in plan.ops if isinstance(op, ReplaceForeignKeyOp))
    assert "DROP CONSTRAINT fk_child_parent" in op.statements[0]
    assert "ON DELETE SET NULL" in op.statements[1]



def test_pg_add_column_with_comment():
    from sqlmodel_sync.ops import AddColumnOp

    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True))
    desired = MetaData()
    Table(
        "t", desired,
        Column("id", Integer, primary_key=True),
        Column("note", String(30), nullable=True, comment="extra note"),
    )
    plan = build(actual, desired)
    op = next(o for o in plan.ops if isinstance(o, AddColumnOp))
    assert op.statements[0].startswith("ALTER TABLE t ADD COLUMN note VARCHAR(30)")
    assert op.statements[1] == "COMMENT ON COLUMN t.note IS 'extra note'"


def test_pg_table_comment_change():
    from sqlmodel_sync.ops import SetTableCommentOp

    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), comment="user table")
    plan = build(actual, desired)
    op = next(o for o in plan.ops if isinstance(o, SetTableCommentOp))
    assert op.statements == ["COMMENT ON TABLE t IS 'user table'"]

    plan = build(desired, actual)
    op = next(o for o in plan.ops if isinstance(o, SetTableCommentOp))
    assert op.statements == ["COMMENT ON TABLE t IS NULL"]


def test_pg_double_renders_double_precision():
    actual = MetaData()
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("d", Double(), nullable=True))
    plan = build(actual, desired)
    create = next(op for op in plan.ops if isinstance(op, CreateTableOp))
    sql = "\n".join(create.statements)
    assert "d DOUBLE PRECISION" in sql
    assert "d DOUBLE," not in sql


def test_pg_new_table_fk_to_unique_index_is_deferred():
    desired = MetaData()
    parent = Table(
        "service_item", desired,
        Column("id", String(36), primary_key=True),
        Column("code", String(50), nullable=False),
    )
    Index("ix_service_item_code", parent.c.code, unique=True)
    Table(
        "service_item_capability", desired,
        Column("id", String(36), primary_key=True),
        Column("service_item_code", String(50), ForeignKey("service_item.code")),
    )
    plan = build(MetaData(), desired)
    child_create = next(
        op for op in plan.ops
        if isinstance(op, CreateTableOp) and op.table.name == "service_item_capability"
    )
    assert "FOREIGN KEY" not in "\n".join(child_create.statements)
    fk_pos = next(i for i, op in enumerate(plan.ops) if isinstance(op, AddForeignKeyOp))
    idx_pos = next(
        i for i, op in enumerate(plan.ops)
        if isinstance(op, CreateIndexOp) and op.index.name == "ix_service_item_code"
    )
    assert idx_pos < fk_pos
