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
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects import mysql

from sqlmodel_sync.desired import from_metadata
from sqlmodel_sync.dialect import get_dialect
from sqlmodel_sync.diff import diff_schema
from sqlmodel_sync.ops import (
    AddForeignKeyOp,
    AlterColumnOp,
    CreateIndexOp,
    CreateTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
    SetTableCommentOp,
)
from sqlmodel_sync.planner import finalize_plan
from sqlmodel_sync.policy import Policy

MY = mysql.dialect()


def build(actual_meta: MetaData, desired_meta: MetaData, policy=None):
    pol = policy or Policy()
    dialect = get_dialect(MY)
    desired = from_metadata(desired_meta, MY)
    actual = from_metadata(actual_meta, MY)
    plan = diff_schema(desired, actual, dialect, pol)
    finalize_plan(plan, dialect, pol)
    return plan


def test_mysql_create_table_ddl():
    actual = MetaData()
    desired = MetaData()
    Table(
        "user", desired,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False, comment="user name"),
        Column("code", String(10), nullable=False),
        UniqueConstraint("code", name="uq_user_code"),
        comment="users",
    )
    plan = build(actual, desired)
    op = next(op for op in plan.ops if isinstance(op, CreateTableOp))
    sql = "\n".join(op.statements)
    assert "id INTEGER NOT NULL AUTO_INCREMENT" in sql
    assert "name VARCHAR(50) NOT NULL COMMENT 'user name'" in sql
    assert "PRIMARY KEY (id)" in sql
    assert "CONSTRAINT uq_user_code UNIQUE (code)" in sql
    assert sql.rstrip().endswith("COMMENT='users'")


def test_mysql_modify_column_restates_full_definition_and_never_applies_skipped_attributes():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("v", String(50), nullable=True))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True),
          Column("v", String(20), nullable=True, server_default=text("'x'")))

    # Narrowing not allowed: the MODIFY statement must keep VARCHAR(50).
    plan = build(actual, desired)
    op = next(op for op in plan.ops if isinstance(op, AlterColumnOp))
    assert op.changes == ("set_default",)
    stmt = op.statements[0]
    assert stmt.startswith("ALTER TABLE t MODIFY COLUMN v ")
    assert "VARCHAR(50)" in stmt and "VARCHAR(20)" not in stmt
    assert "DEFAULT 'x'" in stmt

    # Allowed: one MODIFY carries every change with the full definition.
    desired2 = MetaData()
    Table("t", desired2, Column("id", Integer, primary_key=True),
          Column("v", String(100), nullable=False, server_default=text("'x'"), comment="note"))
    plan = build(actual, desired2)
    op = next(op for op in plan.ops if isinstance(op, AlterColumnOp))
    stmt = op.statements[0]
    assert len(op.statements) == 1
    assert "MODIFY COLUMN v VARCHAR(100) NOT NULL DEFAULT 'x' COMMENT 'note'" in stmt

    # Title says "never applies skipped attributes": with allow_narrow the type changes too.
    plan = build(actual, desired, policy=Policy(allow_narrow=True))
    op = next(op for op in plan.ops if isinstance(op, AlterColumnOp))
    assert "VARCHAR(20)" in op.statements[0]


def test_mysql_index_ddl():
    actual = MetaData()
    Table("t", actual, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer))
    desired = MetaData()
    Table("t", desired, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "a"), Index("ix_t_ab", "a", "b", unique=True))
    plan = build(actual, desired)
    stmts = [s for op in plan.ops if isinstance(op, CreateIndexOp) for s in op.statements]
    assert "CREATE INDEX ix_t_a ON t (a)" in stmts
    assert "CREATE UNIQUE INDEX ix_t_ab ON t (a, b)" in stmts

    actual2 = MetaData()
    Table("t", actual2, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "a"))
    desired2 = MetaData()
    Table("t", desired2, Column("id", Integer, primary_key=True), Column("a", Integer), Column("b", Integer),
          Index("ix_t_a", "b"))
    plan = build(actual2, desired2, policy=Policy(replace_named_indexes=True))
    op = next(op for op in plan.ops if isinstance(op, ReplaceIndexOp))
    assert op.statements[0] == "DROP INDEX ix_t_a ON t"
    assert op.statements[1] == "CREATE INDEX ix_t_a ON t (b)"


def test_mysql_constraint_replacements_and_table_comment():
    actual = MetaData()
    Table("parent", actual, Column("id", Integer, primary_key=True))
    Table(
        "child", actual,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer), Column("code", String(10)), Column("code2", String(10)), Column("age", Integer),
        UniqueConstraint("code", name="uq_child_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_parent", ondelete="CASCADE"),
        CheckConstraint("age > 0", name="ck_child_age"),
    )
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table(
        "child", desired,
        Column("id", Integer, primary_key=True),
        Column("pid", Integer), Column("code", String(10)), Column("code2", String(10)), Column("age", Integer),
        UniqueConstraint("code2", name="uq_child_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_child_parent", ondelete="SET NULL"),
        CheckConstraint("age >= 0", name="ck_child_age"),
    )
    desired.tables["child"].comment = "child table"
    plan = build(actual, desired, policy=Policy(replace_named_constraints=True))
    fk = next(op for op in plan.ops if isinstance(op, ReplaceForeignKeyOp))
    assert fk.statements[0] == "ALTER TABLE child DROP FOREIGN KEY fk_child_parent"
    assert "ADD CONSTRAINT fk_child_parent FOREIGN KEY (pid) REFERENCES parent (id) ON DELETE SET NULL" in fk.statements[1]
    uq = next(op for op in plan.ops if isinstance(op, ReplaceUniqueOp))
    assert uq.statements[0] == "ALTER TABLE child DROP INDEX uq_child_code"
    assert "ADD CONSTRAINT uq_child_code UNIQUE (code2)" in uq.statements[1]
    ck = next(op for op in plan.ops if isinstance(op, ReplaceCheckOp))
    assert ck.statements[0] == "ALTER TABLE child DROP CHECK ck_child_age"
    assert "ADD CONSTRAINT ck_child_age CHECK (age >= 0)" in ck.statements[1]
    comment = next(op for op in plan.ops if isinstance(op, SetTableCommentOp))
    assert comment.statements == ["ALTER TABLE child COMMENT = 'child table'"]


def test_mysql_relax_constraint_ddl():
    from sqlmodel_sync.guard import guard_plan
    from sqlmodel_sync.ops import DropCheckOp, DropForeignKeyOp, DropUniqueOp

    actual = MetaData()
    Table("parent", actual, Column("id", Integer, primary_key=True))
    Table(
        "t", actual,
        Column("id", Integer, primary_key=True), Column("pid", Integer),
        Column("code", String(10)), Column("age", Integer),
        UniqueConstraint("code", name="uq_t_code"),
        ForeignKeyConstraint(["pid"], ["parent.id"], name="fk_t_pid"),
        CheckConstraint("age > 0", name="ck_t_age"),
    )
    desired = MetaData()
    Table("parent", desired, Column("id", Integer, primary_key=True))
    Table("t", desired, Column("id", Integer, primary_key=True), Column("pid", Integer),
          Column("code", String(10)), Column("age", Integer))
    plan = build(actual, desired, policy=Policy(allow_relax_constraints=True))
    guard_plan(plan)
    fk = next(op for op in plan.ops if isinstance(op, DropForeignKeyOp))
    assert fk.statements == ["ALTER TABLE t DROP FOREIGN KEY fk_t_pid"]
    uq = next(op for op in plan.ops if isinstance(op, DropUniqueOp))
    assert uq.statements == ["ALTER TABLE t DROP INDEX uq_t_code"]
    ck = next(op for op in plan.ops if isinstance(op, DropCheckOp))
    assert ck.statements == ["ALTER TABLE t DROP CHECK ck_t_age"]


def _service_item_meta(parent_index: bool = True) -> MetaData:
    m = MetaData()
    parent = Table(
        "service_item", m,
        Column("id", String(36), primary_key=True),
        Column("code", String(50), nullable=False),
    )
    if parent_index:
        Index("ix_service_item_code", parent.c.code, unique=True)
    Table(
        "service_item_capability", m,
        Column("id", String(36), primary_key=True),
        Column("service_item_code", String(50), ForeignKey("service_item.code")),
    )
    return m


def test_mysql_new_table_fk_to_unique_index_is_deferred():
    desired = _service_item_meta(parent_index=True)
    plan = build(MetaData(), desired)

    child_create = next(
        op for op in plan.ops
        if isinstance(op, CreateTableOp) and op.table.name == "service_item_capability"
    )
    assert "FOREIGN KEY" not in "\n".join(child_create.statements)
    assert child_create.skip_foreign_keys
    fk_ops = [op for op in plan.ops if isinstance(op, AddForeignKeyOp)]
    assert len(fk_ops) == 1
    assert fk_ops[0].table_name == "service_item_capability"
    assert "FOREIGN KEY (service_item_code) REFERENCES service_item (code)" in fk_ops[0].statements[0]

    index_pos = next(
        i for i, op in enumerate(plan.ops)
        if isinstance(op, CreateIndexOp) and op.index.name == "ix_service_item_code"
    )
    fk_pos = next(i for i, op in enumerate(plan.ops) if isinstance(op, AddForeignKeyOp))
    child_pos = next(
        i for i, op in enumerate(plan.ops)
        if isinstance(op, CreateTableOp) and op.table.name == "service_item_capability"
    )
    assert child_pos < index_pos < fk_pos


def test_mysql_half_migrated_fk_retry_orders_index_before_fk():
    actual = MetaData()
    Table(
        "service_item", actual,
        Column("id", String(36), primary_key=True),
        Column("code", String(50), nullable=False),
    )
    desired = _service_item_meta(parent_index=True)
    plan = build(actual, desired)

    assert not any(
        isinstance(op, CreateTableOp) and op.table.name == "service_item"
        for op in plan.ops
    )
    index_pos = next(
        i for i, op in enumerate(plan.ops)
        if isinstance(op, CreateIndexOp) and op.index.name == "ix_service_item_code"
    )
    fk_pos = next(i for i, op in enumerate(plan.ops) if isinstance(op, AddForeignKeyOp))
    assert index_pos < fk_pos


def test_mysql_self_referential_fk_to_unique_index_is_deferred():
    desired = MetaData()
    Table(
        "node", desired,
        Column("id", String(36), primary_key=True),
        Column("code", String(20), nullable=False),
        Column("parent_code", String(20), ForeignKey("node.code")),
        Index("ix_node_code", "code", unique=True),
    )
    plan = build(MetaData(), desired)
    create = next(op for op in plan.ops if isinstance(op, CreateTableOp))
    assert "FOREIGN KEY" not in "\n".join(create.statements)
    index_pos = next(i for i, op in enumerate(plan.ops) if isinstance(op, CreateIndexOp))
    fk_pos = next(i for i, op in enumerate(plan.ops) if isinstance(op, AddForeignKeyOp))
    assert index_pos < fk_pos
