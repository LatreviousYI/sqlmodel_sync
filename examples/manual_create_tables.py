"""Manual smoke test: create real tables with sync_schema().

This is an example/manual script, not part of the library API.  It uses a
SQLModel MetaData and a user-provided SQLAlchemy Engine (the library never
creates engines/drivers itself).

Usage (PowerShell):

    # PostgreSQL: creates a dedicated schema in the target database
    $env:SQLMODEL_SYNC_DEMO_DSN = "postgresql+psycopg://user:pass@host:5432/postgres"
    .venv\\Scripts\\python.exe examples\\manual_create_tables.py

    # MySQL: creates a dedicated database
    $env:SQLMODEL_SYNC_DEMO_DSN = "mysql+pymysql://root:pass@host:3306/"
    .venv\\Scripts\\python.exe examples\\manual_create_tables.py

    # If no env var is set, uses a local SQLite file: manual_sync_demo.db

Tables are deliberately left in place for manual inspection.  The script
prints the cleanup SQL at the end.
"""

from __future__ import annotations

import os
import secrets
import sys
import time
from pathlib import Path
from typing import List, Optional

# Allow running directly from a source checkout without installing the package
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.exists() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sqlalchemy import CheckConstraint, create_engine, event, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.engine import make_url
from sqlmodel import Field, Relationship, SQLModel

from sqlmodel_sync import sync_schema


class DemoTeam(SQLModel, table=True):
    __tablename__ = "demo_team"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True, max_length=50)
    members: List["DemoHero"] = Relationship(back_populates="team")


class DemoHeroTagLink(SQLModel, table=True):
    __tablename__ = "demo_hero_tag_link"
    hero_id: Optional[int] = Field(default=None, foreign_key="demo_hero.id", primary_key=True)
    tag_id: Optional[int] = Field(default=None, foreign_key="demo_tag.id", primary_key=True)


class DemoTag(SQLModel, table=True):
    __tablename__ = "demo_tag"
    id: Optional[int] = Field(default=None, primary_key=True)
    label: str = Field(index=True, max_length=30)
    heroes: List["DemoHero"] = Relationship(back_populates="tags", link_model=DemoHeroTagLink)


class DemoHero(SQLModel, table=True):
    __tablename__ = "demo_hero"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, max_length=50)
    age: Optional[int] = Field(default=None)
    team_id: Optional[int] = Field(default=None, foreign_key="demo_team.id", ondelete="SET NULL")
    team: Optional["DemoTeam"] = Relationship(back_populates="members")
    tags: List["DemoTag"] = Relationship(back_populates="heroes", link_model=DemoHeroTagLink)
    __table_args__ = (CheckConstraint("age IS NULL OR age >= 0", name="ck_demo_hero_age"),)


for _model in (DemoTeam, DemoTag, DemoHero, DemoHeroTagLink):
    try:
        _model.model_rebuild()
    except Exception:
        pass

DEMO_MODELS = [DemoTeam, DemoHero, DemoTag, DemoHeroTagLink]


def _prepare_target(dsn: str):
    """Return (demo_engine, admin_engine, description, cleanup_sql)."""
    url = make_url(dsn)
    backend = url.get_backend_name()

    if backend == "postgresql":
        admin = create_engine(dsn, pool_pre_ping=True)
        schema = "sqlmodel_sync_manual_" + time.strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)
        with admin.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        engine = create_engine(dsn, pool_pre_ping=True)

        @event.listens_for(engine, "connect")
        def _set_search_path(dbapi_connection, _record):
            with dbapi_connection.cursor() as cur:
                cur.execute(f'SET search_path TO "{schema}"')
            # PostgreSQL SET is transactional; commit so pool rollback cannot undo it.
            dbapi_connection.commit()

        return (
            engine,
            admin,
            f"PostgreSQL schema {schema!r} in database {url.database!r}",
            f'DROP SCHEMA IF EXISTS "{schema}" CASCADE;',
        )

    if backend in ("mysql", "mariadb"):
        admin = create_engine(dsn, pool_pre_ping=True)
        database = "sqlmodel_sync_manual_" + time.strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)
        with admin.begin() as conn:
            conn.exec_driver_sql(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        engine = create_engine(url.set(database=database), pool_pre_ping=True)
        return (
            engine,
            admin,
            f"MySQL database {database!r}",
            f"DROP DATABASE IF EXISTS `{database}`;",
        )

    # SQLite (default for local manual testing)
    engine = create_engine(dsn)
    db_file = url.database
    if db_file and db_file != ":memory:":
        db_file = str(Path(db_file).resolve())
    return engine, None, f"SQLite database {db_file!r}", f"delete file: {db_file}"


def main() -> None:
    dsn = os.environ.get("SQLMODEL_SYNC_DEMO_DSN", "sqlite:///manual_sync_demo.db")
    try:
        engine, admin, description, cleanup_sql = _prepare_target(dsn)
    except OperationalError as exc:
        message = str(exc)
        print("数据库连接失败，请检查 SQLMODEL_SYNC_DEMO_DSN。")
        if "password authentication failed" in message.lower():
            print("认证失败提示：")
            print("  1. 确认 DSN 中写的是真实密码，而不是示例里的 <密码> 占位符；")
            print("  2. 密码中的 @ 在 URL 里必须写成 %40（PowerShell 建议用单引号赋值）；")
            print("  3. 可先用 SQLAlchemy create_engine(dsn).connect() 单独验证连接。")
        raise
    try:
        print(f"Target: {description}")
        result = sync_schema(engine, models=DEMO_MODELS)
        print("\n=== first sync_schema() ===")
        print(result.summary())
        print(result.explain())

        second = sync_schema(engine, models=DEMO_MODELS)
        print("\n=== second sync_schema() (should be no-op) ===")
        print(second.summary())
        if second.plan.ops or second.skipped or second.notices:
            print(second.explain())

        tables = sorted(t for t in inspect(engine).get_table_names() if t != "_sqlmodel_sync_log")
        print("\nTables now in target:", ", ".join(tables))
        print("Audit table: _sqlmodel_sync_log")
        print("\nTables were left in place for manual inspection.")
        print(f"Cleanup SQL: {cleanup_sql}")
    finally:
        engine.dispose()
        if admin is not None:
            admin.dispose()


if __name__ == "__main__":
    main()
