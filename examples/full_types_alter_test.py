"""Manual test: alter the tables created by full_types_manual_test.py to v2.

It connects to the *existing* isolated PostgreSQL schema / MySQL database
created by ``full_types_manual_test.py``, applies the v2 SQLModel definitions
(``full_types_models_v2.py``) through ``sync_schema()``, then verifies the
altered column attributes, idempotency, and that existing rows are preserved.

Run ``full_types_manual_test.py`` first.  Then:

    # PostgreSQL
    $env:SQLMODEL_SYNC_TYPES_DSN = 'postgresql+psycopg://user:pass@host:5432/postgres'
    $env:SQLMODEL_SYNC_TARGET_SCHEMA = 'sqlmodel_sync_types_...'   # optional if only one exists
    .venv\\Scripts\\python.exe examples\\full_types_alter_test.py

    # MySQL
    $env:SQLMODEL_SYNC_TYPES_DSN = 'mysql+pymysql://root:pass@host:3306/'
    $env:SQLMODEL_SYNC_TARGET_DATABASE = 'sqlmodel_sync_types_...' # optional if only one exists
    .venv\\Scripts\\python.exe examples\\full_types_alter_test.py

If no target env var / --schema / --database is given and exactly one
``sqlmodel_sync_types_*`` namespace exists, it is selected automatically.
Tables and data are left in place for manual inspection; cleanup SQL is
printed at the end.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

# Allow running directly from a source checkout without installing the package
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.exists() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from full_types_models_v2 import ALL_TYPES_MODELS_V2
from sqlmodel_sync import sync_schema

TABLE_NAMES = [m.__tablename__ for m in ALL_TYPES_MODELS_V2]


def _choose_target(dsn: str, explicit_schema: str | None, explicit_database: str | None):
    url = make_url(dsn)
    backend = url.get_backend_name()

    if backend == "postgresql":
        admin = create_engine(dsn, pool_pre_ping=True)
        schema = explicit_schema or os.environ.get("SQLMODEL_SYNC_TARGET_SCHEMA")
        if not schema:
            with admin.connect() as conn:
                candidates = [
                    r[0]
                    for r in conn.execute(
                        text(
                            "SELECT nspname FROM pg_namespace "
                            "WHERE nspname LIKE 'sqlmodel_sync_types_%' ORDER BY nspname"
                        )
                    )
                ]
            if not candidates:
                raise SystemExit(
                    "No sqlmodel_sync_types_* schema found. Run full_types_manual_test.py first "
                    "with the same SQLMODEL_SYNC_TYPES_DSN."
                )
            if len(candidates) > 1:
                raise SystemExit(
                    "Multiple sqlmodel_sync_types_* schemas found:\n  "
                    + "\n  ".join(candidates)
                    + "\nSet SQLMODEL_SYNC_TARGET_SCHEMA or pass --schema."
                )
            schema = candidates[0]

        with admin.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_namespace WHERE nspname = :s"), {"s": schema}
            ).scalar()
        if not exists:
            raise SystemExit(f"PostgreSQL schema {schema!r} does not exist.")

        engine = create_engine(dsn, pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _set_search_path(dbapi_connection, _record):
            with dbapi_connection.cursor() as cur:
                cur.execute(f'SET search_path TO "{schema}"')
            # PostgreSQL SET is transactional; commit so pool rollback cannot undo it.
            dbapi_connection.commit()

        description = f"PostgreSQL {url.host}:{url.port or 5432}/{url.database} schema={schema!r}"
        cleanup = f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;'
        return engine, admin, description, cleanup

    if backend == "mysql":
        admin = create_engine(dsn, pool_pre_ping=True)
        database = explicit_database or os.environ.get("SQLMODEL_SYNC_TARGET_DATABASE")
        if not database:
            with admin.connect() as conn:
                candidates = sorted(
                    r[0]
                    for r in conn.execute(text("SHOW DATABASES"))
                    if str(r[0]).startswith("sqlmodel_sync_types_")
                )
            if not candidates:
                raise SystemExit(
                    "No sqlmodel_sync_types_* database found. Run full_types_manual_test.py first "
                    "with the same SQLMODEL_SYNC_TYPES_DSN."
                )
            if len(candidates) > 1:
                raise SystemExit(
                    "Multiple sqlmodel_sync_types_* databases found:\n  "
                    + "\n  ".join(candidates)
                    + "\nSet SQLMODEL_SYNC_TARGET_DATABASE or pass --database."
                )
            database = candidates[0]

        with admin.connect() as conn:
            exists = conn.execute(
                text(
                    "SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = :s"
                ),
                {"s": database},
            ).scalar()
        if not exists:
            raise SystemExit(f"MySQL database {database!r} does not exist.")

        engine = create_engine(url.set(database=database), pool_pre_ping=True)
        description = f"MySQL {url.host}:{url.port or 3306} database={database!r}"
        cleanup = f"DROP DATABASE IF EXISTS `{database}`;"
        return engine, admin, description, cleanup

    raise SystemExit(
        f"this manual test supports only PostgreSQL and MySQL, got DSN backend {backend!r}"
    )


def _missing_v1_tables(engine) -> list[str]:
    existing = set(inspect(engine).get_table_names())
    return [name for name in TABLE_NAMES if name not in existing]


def _ensure_baseline(engine) -> tuple[dict, dict[str, int]]:
    """Make sure at least one child row exists, then snapshot rows & counts."""
    with engine.begin() as conn:
        child = conn.execute(
            text(
                "SELECT id, parent_id, name, bool_flag, status, server_default_text, enum_val "
                "FROM alltypes_child ORDER BY id LIMIT 1"
            )
        ).mappings().first()
        if child is None:
            parent_id = conn.execute(
                text("SELECT id FROM alltypes_parent ORDER BY id LIMIT 1")
            ).scalar()
            suffix = secrets.token_hex(3)
            if parent_id is None:
                conn.execute(
                    text("INSERT INTO alltypes_parent (name, code) VALUES (:name, :code)"),
                    {"name": f"baseline-parent-{suffix}", "code": f"BASE-{suffix}"},
                )
                parent_id = conn.execute(
                    text("SELECT id FROM alltypes_parent WHERE code = :code"),
                    {"code": f"BASE-{suffix}"},
                ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO alltypes_child "
                    "(parent_id, name, bool_flag, status, server_default_text, enum_val) "
                    "VALUES (:parent_id, :name, :flag, 'draft', 'default-value', 'draft')"
                ),
                {
                    "parent_id": parent_id,
                    "name": f"baseline-child-{suffix}",
                    "flag": False,
                },
            )
            child = conn.execute(
                text(
                    "SELECT id, parent_id, name, bool_flag, status, server_default_text, enum_val "
                    "FROM alltypes_child ORDER BY id LIMIT 1"
                )
            ).mappings().first()

        counts = {
            name: int(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one())
            for name in TABLE_NAMES
        }
    return dict(child), counts


def _type_len(col) -> int | None:
    return getattr(col["type"], "length", None)


def _precision(col) -> int | None:
    return getattr(col["type"], "precision", None)


def _scale(col) -> int | None:
    return getattr(col["type"], "scale", None)


def _verify_v2(engine) -> bool:
    print("\n=== 4) verify altered column attributes ===")
    problems: list[str] = []

    def expect(label: str, actual, expected) -> None:
        good = actual == expected
        print(f"  [{'OK' if good else 'FAIL'}] {label}: {actual!r}")
        if not good:
            problems.append(f"{label}: expected {expected!r}, got {actual!r}")

    insp = inspect(engine)

    def child_cols() -> dict:
        return {c["name"]: c for c in insp.get_columns("alltypes_child")}

    cols = child_cols()
    expect("alltypes_child.name length", _type_len(cols["name"]), 200)
    expect("alltypes_child.name comment", cols["name"].get("comment"), "display name v2")
    expect("alltypes_child.nullable_text length", _type_len(cols["nullable_text"]), 300)
    expect(
        "alltypes_child.nullable_text comment",
        cols["nullable_text"].get("comment"),
        "optional text v2",
    )
    expect("alltypes_child.notes comment", cols["notes"].get("comment"), "long text v2")
    expect("alltypes_child.char_code length", _type_len(cols["char_code"]), 12)
    expect("alltypes_child.char_code comment", cols["char_code"].get("comment"), "char code v2")
    expect("alltypes_child.small_int comment", cols["small_int"].get("comment"), "small int v2")
    expect("alltypes_child.big_int comment", cols["big_int"].get("comment"), "big int v2")
    expect("alltypes_child.float_val comment", cols["float_val"].get("comment"), "float value v2")
    expect("alltypes_child.bool_flag nullable", cols["bool_flag"]["nullable"], True)
    expect("alltypes_child.bool_flag comment", cols["bool_flag"].get("comment"), "boolean flag v2")
    expect("alltypes_child.amount precision", _precision(cols["amount"]), 14)
    expect("alltypes_child.amount scale", _scale(cols["amount"]), 2)
    expect("alltypes_child.price precision", _precision(cols["price"]), 14)
    expect("alltypes_child.price comment", cols["price"].get("comment"), "price v2")
    expect("alltypes_child.status default contains active", "active" in str(cols["status"].get("default")), True)
    expect("alltypes_child.status comment", cols["status"].get("comment"), "workflow status v2")
    expect(
        "alltypes_child.server_default_text length",
        _type_len(cols["server_default_text"]),
        64,
    )
    expect(
        "alltypes_child.server_default_text default contains new-default",
        "new-default" in str(cols["server_default_text"].get("default")),
        True,
    )
    expect(
        "alltypes_child.server_default_text comment",
        cols["server_default_text"].get("comment"),
        "server default text v2",
    )
    expect("alltypes_child.unique_text length", _type_len(cols["unique_text"]), 60)
    expect("alltypes_child.unique_text comment", cols["unique_text"].get("comment"), "unique text v2")
    expect("alltypes_child.unique_index_text length", _type_len(cols["unique_index_text"]), 80)
    expect(
        "alltypes_child.unique_index_text comment",
        cols["unique_index_text"].get("comment"),
        "unique index text v2",
    )
    expect("alltypes_child.json_data comment", cols["json_data"].get("comment"), "json payload v2")
    expect("alltypes_child.binary_data comment", cols["binary_data"].get("comment"), "binary payload v2")
    expect("alltypes_child.uuid_val comment", cols["uuid_val"].get("comment"), "uuid value v2")
    expect(
        "alltypes_child.enum_val default contains active",
        "active" in str(cols["enum_val"].get("default")),
        True,
    )
    expect("alltypes_child.enum_val comment", cols["enum_val"].get("comment"), "enum value v2")
    expect("alltypes_child.date_val comment", cols["date_val"].get("comment"), "date value v2")
    expect("alltypes_child.time_val comment", cols["time_val"].get("comment"), "time value v2")
    expect("alltypes_child.created_at comment", cols["created_at"].get("comment"), "child created v2")
    expect("alltypes_child.updated_at comment", cols["updated_at"].get("comment"), "child updated v2")
    expect("alltypes_child.remarks exists", "remarks" in cols, True)
    if "remarks" in cols:
        expect("alltypes_child.remarks length", _type_len(cols["remarks"]), 120)
        expect("alltypes_child.remarks nullable", cols["remarks"]["nullable"], True)
        expect("alltypes_child.remarks comment", cols["remarks"].get("comment"), "extra remarks v2")

    expect(
        "alltypes_child table comment",
        insp.get_table_comment("alltypes_child").get("text"),
        "comprehensive child table v2",
    )

    parent_cols = {c["name"]: c for c in insp.get_columns("alltypes_parent")}
    expect("alltypes_parent.name length", _type_len(parent_cols["name"]), 128)
    expect("alltypes_parent.name comment", parent_cols["name"].get("comment"), "parent name v2")
    expect("alltypes_parent.code comment", parent_cols["code"].get("comment"), "parent code v2")
    expect(
        "alltypes_parent.created_at comment",
        parent_cols["created_at"].get("comment"),
        "parent created v2",
    )
    expect(
        "alltypes_parent.updated_at comment",
        parent_cols["updated_at"].get("comment"),
        "parent updated v2",
    )
    expect(
        "alltypes_parent table comment",
        insp.get_table_comment("alltypes_parent").get("text"),
        "alltypes parent table v2",
    )

    tag_cols = {c["name"]: c for c in insp.get_columns("alltypes_tag")}
    expect("alltypes_tag.label length", _type_len(tag_cols["label"]), 64)
    expect("alltypes_tag.label comment", tag_cols["label"].get("comment"), "tag label v2")

    profile_cols = {c["name"]: c for c in insp.get_columns("alltypes_profile")}
    expect("alltypes_profile.bio comment", profile_cols["bio"].get("comment"), "profile bio v2")

    print(f"  -> {len(problems)} problem(s)")
    return not problems


def main() -> int:
    parser = argparse.ArgumentParser(description="Alter the v1 full-types test tables to v2")
    parser.add_argument("--schema", help="existing PostgreSQL schema to alter")
    parser.add_argument("--database", help="existing MySQL database to alter")
    args = parser.parse_args()

    dsn = os.environ.get("SQLMODEL_SYNC_TYPES_DSN") or os.environ.get("SQLMODEL_SYNC_DEMO_DSN")
    if not dsn:
        print(
            "Missing DSN. Set SQLMODEL_SYNC_TYPES_DSN to the same PostgreSQL/MySQL URL used by "
            "full_types_manual_test.py.",
            file=sys.stderr,
        )
        return 2

    try:
        engine, admin, description, cleanup = _choose_target(dsn, args.schema, args.database)
    except OperationalError as exc:
        print("Database connection failed; check SQLMODEL_SYNC_TYPES_DSN and target name.")
        print(f"  {str(exc).splitlines()[0]}")
        return 2

    status = 0
    try:
        print("Target:", description)
        missing = _missing_v1_tables(engine)
        if missing:
            print(
                "FAIL: target is missing tables created by full_types_manual_test.py: "
                + ", ".join(missing)
            )
            return 1

        baseline, counts_before = _ensure_baseline(engine)
        print("Baseline child row before migration:", baseline)
        print("Row counts before:", counts_before)

        print("\n=== 1) apply v2 changes: sync_schema(engine, models=ALL_TYPES_MODELS_V2) ===")
        first = sync_schema(engine, models=ALL_TYPES_MODELS_V2)
        print(first.summary())
        print(first.explain())
        if first.blocked or not first.ok or first.skipped:
            print("FAIL: v2 apply had blocked/skipped/failed operations")
            status = 1

        print("\n=== 2) second sync_schema(mode='apply') — idempotency check ===")
        second = sync_schema(engine, models=ALL_TYPES_MODELS_V2)
        print(second.summary())
        if second.plan.ops or second.blocked or second.skipped:
            print("FAIL: second sync was not a no-op:")
            print(second.explain())
            status = 1
        else:
            print("OK: second sync is a no-op")
            for notice in second.notices:
                print("  notice:", notice.describe())

        print("\n=== 3) reflected schema after v2 ===")
        insp = inspect(engine)
        for table in TABLE_NAMES:
            print(f"\n[{table}]")
            for col in insp.get_columns(table):
                print(
                    "  "
                    f"{col['name']:<22} {str(col['type']):<34} "
                    f"null={str(col['nullable']):<5} "
                    f"default={col.get('default')!r:<30} "
                    f"comment={col.get('comment')!r}"
                )
            tcomment = insp.get_table_comment(table).get("text")
            if tcomment is not None:
                print("  table comment:", repr(tcomment))

        if not _verify_v2(engine):
            status = 1

        print("\n=== 5) existing rows preserved? ===")
        counts_after = {
            name: int(engine.connect().execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one())
            for name in TABLE_NAMES
        }
        print("  row counts before:", counts_before)
        print("  row counts after :", counts_after)
        if counts_after != counts_before:
            print("  FAIL: row counts changed during schema alter")
            status = 1
        else:
            print("  OK: row counts unchanged")

        with engine.connect() as conn:
            after = conn.execute(
                text(
                    "SELECT id, parent_id, name, bool_flag, status, server_default_text, enum_val "
                    "FROM alltypes_child WHERE id = :id"
                ),
                {"id": baseline["id"]},
            ).mappings().first()
        after = dict(after) if after is not None else None
        print("  baseline row before:", baseline)
        print("  baseline row after :", after)
        if after != baseline:
            print("  FAIL: existing row values changed (defaults change must not rewrite old rows)")
            status = 1
        else:
            print("  OK: existing row values unchanged (old defaults preserved)")

        print("\n=== 6) insert a new row via new v2 defaults ===")
        suffix = secrets.token_hex(3)
        new_name = f"child-v2-{suffix}"
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO alltypes_child (parent_id, name) VALUES (:parent_id, :name)"
                ),
                {"parent_id": baseline["parent_id"], "name": new_name},
            )
            row = conn.execute(
                text(
                    "SELECT status, server_default_text, enum_val "
                    "FROM alltypes_child WHERE name = :name"
                ),
                {"name": new_name},
            ).mappings().one()
            print("  new child row defaults:", dict(row))
        if (
            row["status"] == "active"
            and row["server_default_text"] == "new-default"
            and row["enum_val"] == "active"
        ):
            print("  OK: new row used v2 defaults (status=active, server_default_text=new-default, enum_val=active)")
        else:
            print("  FAIL: new row did not use v2 defaults")
            status = 1

        print("\n=== 7) final sync_schema(mode='plan') ===")
        final = sync_schema(engine, models=ALL_TYPES_MODELS_V2, mode="plan")
        print(final.summary())
        if final.plan.ops or final.skipped or final.blocked:
            print("FAIL: final plan found remaining operations:")
            print(final.explain())
            status = 1
        else:
            print("OK: v2 schema is converged")
    finally:
        engine.dispose()
        if admin is not None:
            admin.dispose()
        print("\nTables and rows were left in place for manual inspection (v2 schema).")
        print("Cleanup SQL:")
        print(f"  {cleanup}")

    return status


if __name__ == "__main__":
    raise SystemExit(main())
