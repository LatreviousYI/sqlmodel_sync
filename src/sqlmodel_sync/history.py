"""Audit trail table for applied synchronisations."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .result import SyncResult

logger = logging.getLogger("sqlmodel_sync")


def _quote(conn: Connection, ident: str) -> str:
    return conn.dialect.identifier_preparer.quote(ident)


def ensure_history_table(conn: Connection, table_name: str) -> None:
    q = _quote(conn, table_name)
    dialect = conn.dialect.name
    if dialect == "postgresql":
        ddl = (
            f"CREATE TABLE IF NOT EXISTS {q} ("
            "id BIGSERIAL PRIMARY KEY, "
            "applied_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "plan_hash VARCHAR(64) NOT NULL, desired_hash VARCHAR(64), actual_hash VARCHAR(64), "
            "dialect VARCHAR(32), app_version VARCHAR(128), duration_ms INTEGER, "
            "applied_ops TEXT, skipped_ops TEXT)"
        )
    elif dialect in ("mysql", "mariadb"):
        ddl = (
            f"CREATE TABLE IF NOT EXISTS {q} ("
            "id BIGINT AUTO_INCREMENT PRIMARY KEY, "
            "applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6), "
            "plan_hash VARCHAR(64) NOT NULL, desired_hash VARCHAR(64), actual_hash VARCHAR(64), "
            "dialect VARCHAR(32), app_version VARCHAR(128), duration_ms INTEGER, "
            "applied_ops LONGTEXT, skipped_ops LONGTEXT)"
        )
    else:
        ddl = (
            f"CREATE TABLE IF NOT EXISTS {q} ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "applied_at TEXT NOT NULL, "
            "plan_hash VARCHAR(64) NOT NULL, desired_hash VARCHAR(64), actual_hash VARCHAR(64), "
            "dialect VARCHAR(32), app_version VARCHAR(128), duration_ms INTEGER, "
            "applied_ops TEXT, skipped_ops TEXT)"
        )
    conn.exec_driver_sql(ddl)


def record_history(
    conn: Connection,
    table_name: str,
    result: SyncResult,
    *,
    app_version: str | None = None,
) -> bool:
    """Write one audit row. Returns True on success; never raises."""
    try:
        ensure_history_table(conn, table_name)
        q = _quote(conn, table_name)
        plan_hash = _plan_hash(result)
        applied = [op.describe() for op in result.applied]
        skipped = [s.describe() for s in result.skipped]
        now = datetime.now(timezone.utc)
        if conn.dialect.name == "postgresql":
            # asyncpg is strict about TIMESTAMPTZ parameters: pass a datetime
            # object instead of an ISO string.
            applied_at = now
        elif conn.dialect.name in ("mysql", "mariadb"):
            applied_at = now.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")
        else:
            applied_at = now.isoformat()
        params = {
            "applied_at": applied_at,
            "plan_hash": plan_hash,
            "desired_hash": result.plan.desired_hash,
            "actual_hash": result.plan.actual_hash,
            "dialect": result.dialect,
            "app_version": app_version,
            "duration_ms": int(result.duration_ms),
            "applied_ops": json.dumps(applied, ensure_ascii=False),
            "skipped_ops": json.dumps(skipped, ensure_ascii=False),
        }
        conn.execute(
            text(
                f"INSERT INTO {q} (applied_at, plan_hash, desired_hash, actual_hash, dialect, "
                "app_version, duration_ms, applied_ops, skipped_ops) "
                "VALUES (:applied_at, :plan_hash, :desired_hash, :actual_hash, :dialect, "
                ":app_version, :duration_ms, :applied_ops, :skipped_ops)"
            ),
            params,
        )
        if conn.dialect.name == "postgresql":
            conn.commit()
        return True
    except Exception as exc:  # pragma: no cover - logging failure must not fail release
        logger.warning("sqlmodel_sync: could not record history row: %s", exc)
        try:
            if conn.dialect.name == "postgresql":
                conn.rollback()
        except Exception:
            pass
        return False


def _plan_hash(result: SyncResult) -> str:
    import hashlib

    payload = "\n".join(op.describe() for op in result.applied)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
