"""Manual end-to-end schema-sync test for ALL field types on MySQL / PostgreSQL.

This script is for manual testing only.  It creates the tables declared in
``full_types_models.py`` in an isolated PostgreSQL schema or MySQL database,
prints the generated SQL and reflected structure, verifies idempotency, and
leaves the tables in place for inspection (printing the cleanup SQL at the end).

Only PostgreSQL and MySQL are supported.  A ``mysql+pymysql://...`` or
``postgresql+psycopg://...`` DSN is expected in the environment:

    # PostgreSQL (isolated schema)
    $env:SQLMODEL_SYNC_TYPES_DSN = "postgresql+psycopg://user:pass@host:5432/postgres"
    .venv\\Scripts\\python.exe examples\\full_types_manual_test.py

    # MySQL (isolated database)
    $env:SQLMODEL_SYNC_TYPES_DSN = "mysql+pymysql://root:pass@host:3306/"
    .venv\\Scripts\\python.exe examples\\full_types_manual_test.py

(``SQLMODEL_SYNC_DEMO_DSN`` is accepted as a fallback for convenience.)
"""

from __future__ import annotations

import os
import secrets
import sys
import time
from pathlib import Path

# Allow running directly from a source checkout without installing the package
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.exists() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from full_types_models import ALL_TYPES_MODELS
from sqlmodel_sync import sync_schema

TABLE_NAMES = [m.__tablename__ for m in ALL_TYPES_MODELS]


def _prepare_target(dsn: str):
    url = make_url(dsn)
    backend = url.get_backend_name()
    stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)

    if backend == "postgresql":
        admin = create_engine(dsn, pool_pre_ping=True)
        schema = f"sqlmodel_sync_types_{stamp}"
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_engine(dsn, pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _set_search_path(dbapi_connection, _record):
            with dbapi_connection.cursor() as cur:
                cur.execute(f'SET search_path TO "{schema}"')
            # SET is transactional in PostgreSQL; commit it so pool rollback
            # when the connection is returned does not discard search_path.
            dbapi_connection.commit()

        description = (
            f"PostgreSQL {url.host}:{url.port or 5432}/{url.database} "
            f"(isolated schema {schema!r})"
        )
        cleanup = f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;'
        return engine, admin, description, cleanup, "SQLMODEL_SYNC_TARGET_SCHEMA", schema

    if backend == "mysql":
        admin = create_engine(dsn, pool_pre_ping=True)
        database = f"sqlmodel_sync_types_{stamp}"
        with admin.begin() as conn:
            conn.exec_driver_sql(
                f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        engine = create_engine(url.set(database=database), pool_pre_ping=True)
        description = f"MySQL {url.host}:{url.port or 3306} (isolated database {database!r})"
        cleanup = f"DROP DATABASE IF EXISTS `{database}`;"
        return engine, admin, description, cleanup, "SQLMODEL_SYNC_TARGET_DATABASE", database

    raise SystemExit(
        f"this manual test supports only PostgreSQL and MySQL, got DSN backend {backend!r}"
    )


def _print_schema(engine) -> None:
    insp = inspect(engine)
    for table in TABLE_NAMES:
        print(f"\n[{table}]")
        for col in insp.get_columns(table):
            print(
                "  "
                f"{col['name']:<22} {str(col['type']):<30} "
                f"null={str(col['nullable']):<5} "
                f"default={col.get('default')!r:<28} "
                f"comment={col.get('comment')!r}"
            )
        indexes = insp.get_indexes(table)
        if indexes:
            print(
                "  indexes:",
                [(i.get("name"), i.get("column_names"), bool(i.get("unique"))) for i in indexes],
            )
        uniques = insp.get_unique_constraints(table)
        if uniques:
            print("  unique constraints:", [(u.get("name"), u.get("column_names")) for u in uniques])
        fks = insp.get_foreign_keys(table)
        if fks:
            print(
                "  foreign keys:",
                [
                    (
                        f.get("name"),
                        f.get("constrained_columns"),
                        f.get("referred_table"),
                        f.get("referred_columns"),
                        f.get("options"),
                    )
                    for f in fks
                ],
            )
        checks = insp.get_check_constraints(table)
        if checks:
            print("  check constraints:", [(c.get("name"), c.get("sqltext")) for c in checks])


def _insert_sample_data(engine) -> bool:
    print("\n=== 4) sample data & database defaults ===")
    ok = True
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO alltypes_parent (name, code) VALUES (:name, :code)"),
                {"name": "parent-1", "code": "P001"},
            )
            parent_id = conn.execute(
                text("SELECT id FROM alltypes_parent WHERE code = :code"), {"code": "P001"}
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO alltypes_child (parent_id, name, bool_flag) "
                    "VALUES (:parent_id, :name, :bool_flag)"
                ),
                {"parent_id": parent_id, "name": "child-1", "bool_flag": False},
            )
            child_id = conn.execute(
                text("SELECT id FROM alltypes_child WHERE name = :name"), {"name": "child-1"}
            ).scalar_one()
            conn.execute(
                text("INSERT INTO alltypes_profile (child_id, bio) VALUES (:cid, :bio)"),
                {"cid": child_id, "bio": "hello profile"},
            )
            conn.execute(text("INSERT INTO alltypes_tag (label) VALUES (:label)"), {"label": "tag-1"})
            tag_id = conn.execute(
                text("SELECT id FROM alltypes_tag WHERE label = :label"), {"label": "tag-1"}
            ).scalar_one()
            conn.execute(
                text(
                    "INSERT INTO alltypes_child_tag_link (child_id, tag_id) VALUES (:cid, :tid)"
                ),
                {"cid": child_id, "tid": tag_id},
            )

            row = conn.execute(
                text(
                    "SELECT status, server_default_text, enum_val, created_at, updated_at "
                    "FROM alltypes_child WHERE id = :id"
                ),
                {"id": child_id},
            ).mappings().one()
            print(
                "  child row defaults:",
                {
                    "status": row["status"],
                    "server_default_text": row["server_default_text"],
                    "enum_val": row["enum_val"],
                    "created_at_is_set": row["created_at"] is not None,
                    "updated_at_is_set": row["updated_at"] is not None,
                },
            )
            assert row["status"] == "draft" and row["server_default_text"] == "default-value"
            assert row["enum_val"] == "draft"
            assert row["created_at"] is not None and row["updated_at"] is not None
            print("  OK: server defaults applied, relationships linked")
    except Exception as exc:
        print(f"  FAIL: sample insert/check failed: {type(exc).__name__}: {exc}")
        return False

    # CHECK constraint enforcement: invalid status must be rejected
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO alltypes_child (parent_id, name, bool_flag, status) "
                    "VALUES (:parent_id, :name, :bool_flag, :status)"
                ),
                {"parent_id": 1, "name": "bad-child", "bool_flag": True, "status": "INVALID"},
            )
    except SQLAlchemyError as exc:
        print(f"  OK: CHECK rejected invalid status ({type(exc).__name__})")
    else:
        print("  FAIL: CHECK constraint did not reject invalid status")
        ok = False
    return ok


def main() -> int:
    dsn = os.environ.get("SQLMODEL_SYNC_TYPES_DSN") or os.environ.get("SQLMODEL_SYNC_DEMO_DSN")
    if not dsn:
        print(
            "Missing DSN. Set SQLMODEL_SYNC_TYPES_DSN to a PostgreSQL or MySQL SQLAlchemy URL, e.g.:\n"
            "  $env:SQLMODEL_SYNC_TYPES_DSN = 'postgresql+psycopg://user:pass@host:5432/postgres'\n"
            "  $env:SQLMODEL_SYNC_TYPES_DSN = 'mysql+pymysql://root:pass@host:3306/'",
            file=sys.stderr,
        )
        return 2

    try:
        engine, admin, description, cleanup, target_env, target_name = _prepare_target(dsn)
    except OperationalError as exc:
        message = str(exc)
        print("Database connection failed; check SQLMODEL_SYNC_TYPES_DSN.")
        if "password authentication failed" in message.lower():
            print("  - check password placeholder / URL-encode special characters (e.g. @ -> %40)")
        print(f"  {message.splitlines()[0]}")
        return 2

    print("Target:", description)
    print("Models:", TABLE_NAMES)
    status = 0
    try:
        first = sync_schema(engine, models=ALL_TYPES_MODELS)
        print("\n=== 1) first sync_schema(mode='apply') ===")
        print(first.summary())
        print(first.explain())
        if first.blocked or not first.ok:
            print("FAIL: first sync had blocked/failed operations")
            status = 1

        print("\n=== 2) second sync_schema(mode='apply') — idempotency check ===")
        second = sync_schema(engine, models=ALL_TYPES_MODELS)
        print(second.summary())
        if second.plan.ops or second.skipped or second.blocked:
            print("FAIL: second sync was not a no-op (schema mismatch / drift):")
            print(second.explain())
            status = 1
        else:
            print("OK: second sync is a no-op")
            if second.notices:
                print("notices (expected: MySQL FK auto-index notices):")
                for notice in second.notices:
                    print("  -", notice.describe())

        print("\n=== 3) reflected database schema ===")
        _print_schema(engine)

        if not _insert_sample_data(engine):
            status = 1

        print("\n=== 5) final sync_schema(mode='plan') ===")
        final = sync_schema(engine, models=ALL_TYPES_MODELS, mode="plan")
        print(final.summary())
        if final.plan.ops or final.skipped or final.blocked:
            print("FAIL: final plan found remaining operations:")
            print(final.explain())
            status = 1
        else:
            print("OK: schema is converged (no pending ops / skipped / blocked)")
    finally:
        engine.dispose()
        if admin is not None:
            admin.dispose()
        print("\nTables and sample rows were left in place for manual inspection.")
        print("Cleanup SQL:")
        print(f"  {cleanup}")
        print("\nNext: test altering these tables to v2 (lengths/comments/defaults/etc.):")
        print(f"  $env:{target_env} = '{target_name}'")
        print("  .venv\\Scripts\\python.exe examples\\full_types_alter_test.py")

    return status


if __name__ == "__main__":
    raise SystemExit(main())
