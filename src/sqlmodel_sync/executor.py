"""Execute a rendered plan against a database connection."""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .dialect.base import BaseDialect
from .dialect.sqlite import SQLiteDialect
from .errors import SyncBlockedError, SyncExecutionError, SQLModelSyncError
from .ops import AddEnumValueOp, Op, Plan, RebuildTableOp
from .policy import Policy
from .precheck import run_prechecks
from .result import SyncResult

logger = logging.getLogger("sqlmodel_sync")


class Executor:
    def __init__(
        self,
        conn: Connection,
        dialect: BaseDialect,
        policy: Policy,
        *,
        engine: Engine | None = None,
    ):
        self.conn = conn
        self.dialect = dialect
        self.policy = policy
        self.engine = engine

    # ------------------------------------------------------------------ entry
    def execute(
        self,
        plan: Plan,
        *,
        mode: str = "apply",
        dry_run: bool = False,
        on_blocked: str | None = None,
    ) -> SyncResult:
        started = time.perf_counter()
        effective_mode = "plan" if dry_run else mode
        on_blocked = on_blocked or self.policy.on_blocked

        result = SyncResult(
            plan=plan,
            skipped=list(plan.skipped),
            notices=list(plan.notices),
            mode=effective_mode,
            dialect=self.dialect.name,
        )

        if self.dialect.name == "postgresql":
            # Clear the implicit read transaction started by introspection.
            try:
                self.conn.rollback()
            except Exception:
                pass
        self._apply_session_timeouts()

        for op in plan.ops:
            if op.status != "pending":
                continue
            run_prechecks(self.conn, op, self.dialect)
        if self.dialect.name == "postgresql":
            # Clear the implicit read transaction started by the prechecks.
            try:
                self.conn.rollback()
            except Exception:
                pass

        result.blocked = [op for op in plan.ops if op.status == "blocked"]
        for op in result.blocked:
            result.warnings.append(f"blocked: {op.describe()} -- {op.block_reason}")

        if effective_mode in ("plan", "check"):
            result.duration_ms = (time.perf_counter() - started) * 1000
            return result

        if result.blocked and on_blocked == "raise":
            result.duration_ms = (time.perf_counter() - started) * 1000
            raise SyncBlockedError(
                f"{len(result.blocked)} operation(s) blocked by prechecks", result=result
            )

        pending = [op for op in plan.ops if op.status == "pending"]
        if pending:
            try:
                if self.dialect.name == "postgresql":
                    self._execute_postgres(pending)
                else:
                    self._execute_sequential(pending)
            except SyncExecutionError as exc:
                result.applied = [op for op in pending if op.status == "applied"]
                result.already_exists = [op for op in pending if op.status == "already_exists"]
                result.blocked = [op for op in plan.ops if op.status == "blocked"]
                result.duration_ms = (time.perf_counter() - started) * 1000
                raise SyncExecutionError(str(exc), op=exc.op, result=result) from exc

        result.applied = [op for op in pending if op.status == "applied"]
        result.already_exists = [op for op in pending if op.status == "already_exists"]
        result.blocked = [op for op in plan.ops if op.status == "blocked"]
        result.duration_ms = (time.perf_counter() - started) * 1000
        return result


    def _apply_session_timeouts(self) -> None:
        """Configure per-session lock/statement timeouts (best effort)."""
        p = self.policy
        try:
            if self.dialect.name == "postgresql":
                applied = False
                if p.db_lock_timeout is not None:
                    ms = max(0, int(p.db_lock_timeout * 1000))
                    self.conn.exec_driver_sql(f"SET lock_timeout = '{ms}ms'")
                    applied = True
                if p.statement_timeout is not None:
                    ms = max(0, int(p.statement_timeout * 1000))
                    self.conn.exec_driver_sql(f"SET statement_timeout = '{ms}ms'")
                    applied = True
                if applied:
                    # SET is transactional in PostgreSQL; commit so it survives
                    # the rollback that precedes DDL execution.
                    self.conn.commit()
            elif self.dialect.name in ("mysql", "mariadb"):
                if p.db_lock_timeout is not None:
                    seconds = max(0, int(round(p.db_lock_timeout)))
                    self.conn.exec_driver_sql(f"SET SESSION lock_wait_timeout = {seconds}")
            elif self.dialect.name == "sqlite":
                if p.db_lock_timeout is not None:
                    ms = max(0, int(p.db_lock_timeout * 1000))
                    self.conn.exec_driver_sql(f"PRAGMA busy_timeout = {ms}")
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("sqlmodel_sync: could not apply session timeouts: %s", exc)

    # -------------------------------------------------------------- execution
    def _execute_sequential(self, ops: list[Op]) -> None:
        for op in ops:
            if isinstance(op, RebuildTableOp):
                self._execute_sqlite_rebuild(op)
            else:
                self._execute_op_on(self.conn, op)

    def _execute_postgres(self, ops: list[Op]) -> None:
        tx = self.conn.begin()
        tx_ops: list[Op] = []
        try:
            for op in ops:
                if op.nontransactional or isinstance(op, AddEnumValueOp):
                    tx.commit()
                    if isinstance(op, AddEnumValueOp) and self.engine is None:
                        # Run in its own transaction and commit before later
                        # operations use the new enum value.
                        own_tx = self.conn.begin()
                        try:
                            self._execute_op_on(self.conn, op)
                            own_tx.commit()
                        except Exception:
                            own_tx.rollback()
                            raise
                    else:
                        if self.engine is None:
                            raise SQLModelSyncError(
                                "CONCURRENTLY operations require sync_schema(engine, ...) with an Engine, "
                                "not an existing Connection"
                            )
                        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as ac:
                            self._execute_op_on(ac, op)
                    tx = self.conn.begin()
                    tx_ops = []
                    continue
                tx_ops.append(op)
                self._execute_op_on(self.conn, op)
            tx.commit()
        except Exception:
            try:
                if tx.is_active:
                    tx.rollback()
            finally:
                for op in tx_ops:
                    if op.status in ("applied", "already_exists"):
                        op.status = "pending"
            raise

    def _execute_op_on(self, conn: Connection, op: Op) -> None:
        if not op.statements:
            op.status = "applied"
            return
        for stmt in op.statements:
            try:
                conn.exec_driver_sql(stmt)
            except SQLAlchemyError as exc:
                if _is_already_exists(exc):
                    op.status = "already_exists"
                    op.block_reason = f"already applied: {exc}"
                    return
                target = op.table or getattr(op, "table_name", None) or "-"
                raise SyncExecutionError(
                    f"{op.kind} failed on {target}: {stmt}\n{exc}", op=op
                ) from exc
        op.status = "applied"

    # ---------------------------------------------------------- SQLite rebuild
    def _execute_sqlite_rebuild(self, op: RebuildTableOp) -> None:
        assert isinstance(self.dialect, SQLiteDialect)
        plan = self.dialect.rebuild_plan(op)
        conn = self.conn
        fk_state = 0
        try:
            fk_state = int(conn.exec_driver_sql("PRAGMA foreign_keys").scalar() or 0)
        except Exception:
            fk_state = 0
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                for stmt in plan.pre_statements:
                    conn.exec_driver_sql(stmt)
                conn.exec_driver_sql(plan.copy_sql)
                old_count = int(conn.exec_driver_sql(plan.count_old_sql).scalar() or 0)
                new_count = int(conn.exec_driver_sql(plan.count_new_sql).scalar() or 0)
                if old_count != new_count:
                    raise SyncExecutionError(
                        f"rebuild row count mismatch for {op.table_name}: {old_count} != {new_count}", op=op
                    )
                conn.exec_driver_sql(plan.drop_old_sql)
                conn.exec_driver_sql(plan.rename_sql)
                for stmt in plan.post_statements:
                    conn.exec_driver_sql(stmt)
                if fk_state:
                    violations = [
                        row
                        for row in conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                        if str(row[0]) == op.table_name
                    ]
                    if violations:
                        raise SyncExecutionError(
                            f"foreign key check failed after rebuilding {op.table_name}: {violations[:3]}",
                            op=op,
                        )
                conn.exec_driver_sql("COMMIT")
            except Exception:
                try:
                    conn.exec_driver_sql("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            try:
                conn.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if fk_state else 'OFF'}")
            except Exception:
                pass
        op.status = "applied"


def _is_already_exists(exc: SQLAlchemyError) -> bool:
    orig = getattr(exc, "orig", exc)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if code in ("42P07", "42701", "42710", "42P06"):
        return True
    args = getattr(orig, "args", ()) or ()
    if args and isinstance(args[0], int):
        if args[0] in (1050, 1060, 1061, 1022, 1826, 1827, 1007, 3822):
            return True
    msg = str(exc).lower()
    tokens = (
        "already exists",
        "duplicate column",
        "duplicate field",
        "duplicate key name",
        "duplicate table",
        "duplicate object",
        "already defined",
        "duplicate constraint",
        "duplicate foreign key constraint",
        "duplicate relation",
        "duplicate index",
    )
    return any(t in msg for t in tokens)
