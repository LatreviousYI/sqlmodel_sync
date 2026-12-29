"""Public API: call sync_schema() from application code."""

from __future__ import annotations

import logging
from typing import Any, Iterable, Sequence

from sqlalchemy import MetaData
from sqlalchemy.engine import Connection, Engine

from .dialect import get_dialect
from .diff import diff_schema
from .errors import SQLModelSyncError, SyncLockError
from .executor import Executor
from .guard import guard_plan
from .history import record_history
from .introspect import from_database
from .desired import from_metadata
from .locking import MigrationLock
from .ops import Plan
from .planner import finalize_plan
from .policy import Policy
from .result import SyncResult

logger = logging.getLogger("sqlmodel_sync")


def sync_schema(
    engine: Engine | Connection,
    metadata: MetaData | None = None,
    *,
    models: Sequence[Any] | None = None,
    include: Iterable[str] | str | None = None,
    exclude: Iterable[str] = (),
    schema: str | None = None,
    mode: str = "apply",
    policy: Policy | None = None,
    dry_run: bool = False,
    on_blocked: str | None = None,
    app_version: str | None = None,
    log: logging.Logger | None = None,
) -> SyncResult:
    """Synchronise database tables with SQLModel metadata.

    The primary entry point of the library.  Safe to call at application
    startup (FastAPI lifespan, Flask app factory, ...): it is idempotent and
    serialised with a database advisory lock.

    Parameters
    ----------
    engine:
        The application's existing SQLAlchemy ``Engine`` or an open ``Connection``.
        The library never creates a new engine or driver: it reuses the
        driver and pool configured by the application.
    metadata:
        Usually ``SQLModel.metadata``.  Defaults to ``SQLModel.metadata``.
    models:
        Optional list of ``table=True`` SQLModel classes; only those tables
        are synchronised (unless ``include`` is given explicitly).
    include / exclude:
        Table name filters.  Tables not included are never introspected or
        touched.
    mode:
        ``"apply"`` (default) executes the plan; ``"plan"`` / ``dry_run`` only
        reports (including read-only prechecks); ``"check"`` is plan mode for CI.
    policy:
        ``Policy`` controlling optional (non-additive) changes.
    """
    resolved_log = log or logger
    if isinstance(include, str):
        include = [include]
    include_list = list(include) if include is not None else None
    exclude_list = list(exclude or ())
    pol = policy or Policy()

    if isinstance(engine, Connection):
        return _sync_connection(
            engine, engine.engine, metadata, models, include_list, exclude_list, schema,
            mode, pol, dry_run, on_blocked, app_version, resolved_log,
        )

    if isinstance(engine, Engine):
        conn = _open_connection(engine)
        try:
            return _sync_connection(
                conn, engine, metadata, models, include_list, exclude_list, schema,
                mode, pol, dry_run, on_blocked, app_version, resolved_log,
            )
        finally:
            conn.close()

    raise TypeError(
        f"unsupported engine type: {type(engine)!r}; pass an existing Engine or Connection "
        "(the library does not create engines from DSN strings)"
    )


async def async_sync_schema(
    async_engine: Any,
    metadata: MetaData | None = None,
    *,
    models: Sequence[Any] | None = None,
    include: Iterable[str] | str | None = None,
    exclude: Iterable[str] = (),
    schema: str | None = None,
    mode: str = "apply",
    policy: Policy | None = None,
    dry_run: bool = False,
    on_blocked: str | None = None,
    app_version: str | None = None,
    log: logging.Logger | None = None,
) -> SyncResult:
    """Async variant for SQLAlchemy ``AsyncEngine`` (reuses the sync core)."""
    resolved_log = log or logger
    if isinstance(include, str):
        include = [include]
    include_list = list(include) if include is not None else None
    exclude_list = list(exclude or ())
    pol = policy or Policy()
    sync_engine = getattr(async_engine, "sync_engine", None)
    if sync_engine is None:
        raise TypeError("async_sync_schema expects an AsyncEngine")

    async with async_engine.connect() as aconn:
        if sync_engine.dialect.name in ("sqlite", "mysql", "mariadb"):
            try:
                # AsyncConnection may have an implicit Transaction already;
                # isolation_level can only be changed after rollback.
                if aconn.in_transaction():
                    await aconn.rollback()
                aconn = await aconn.execution_options(isolation_level="AUTOCOMMIT")
            except Exception:
                pass

        def _run(sync_conn: Connection) -> SyncResult:
            return _sync_connection(
                sync_conn, sync_engine, metadata, models, include_list, exclude_list, schema,
                mode, pol, dry_run, on_blocked, app_version, resolved_log,
            )

        return await aconn.run_sync(_run)


def _open_connection(engine: Engine) -> Connection:
    conn = engine.connect()
    if engine.dialect.name in ("sqlite", "mysql", "mariadb"):
        try:
            conn = conn.execution_options(isolation_level="AUTOCOMMIT")
        except Exception:
            pass
    return conn


def _resolve_metadata(
    metadata: MetaData | None,
    models: Sequence[Any] | None,
    include: list[str] | None,
) -> tuple[MetaData, list[str] | None]:
    if metadata is None and models:
        tables = []
        for model in models:
            table = getattr(model, "__table__", None)
            if table is None:
                raise SQLModelSyncError(
                    f"{model!r} is not a table model (missing __table__); use table=True in SQLModel"
                )
            tables.append(table)
        metas = {t.metadata for t in tables}
        if len(metas) != 1:
            raise SQLModelSyncError("all models passed to sync_schema must share one MetaData")
        metadata = metas.pop()
        model_names = [t.name for t in tables]
        include = model_names if include is None else [n for n in include if n in model_names]
    if metadata is None:
        try:
            from sqlmodel import SQLModel

            metadata = SQLModel.metadata
        except Exception as exc:  # pragma: no cover - sqlmodel is a hard dependency
            raise SQLModelSyncError("metadata is required when SQLModel is unavailable") from exc
    return metadata, include


def _sync_connection(
    conn: Connection,
    engine: Engine | None,
    metadata: MetaData | None,
    models: Sequence[Any] | None,
    include: list[str] | None,
    exclude: list[str],
    schema: str | None,
    mode: str,
    policy: Policy,
    dry_run: bool,
    on_blocked: str | None,
    app_version: str | None,
    log: logging.Logger,
) -> SyncResult:
    metadata, include = _resolve_metadata(metadata, models, include)
    dialect_wrap = get_dialect(conn.dialect)
    sa_dialect = conn.dialect
    url_key = ""
    try:
        url_key = conn.engine.url.render_as_string(hide_password=True)
    except Exception:
        url_key = str(id(engine))
    lock_key = f"{url_key}|{schema or ''}"
    lock = MigrationLock(
        conn,
        sa_dialect.name,
        key=lock_key,
        timeout=policy.lock_timeout,
        retry_interval=0.2,
    )
    acquired = lock.acquire()
    if not acquired:
        if policy.on_lock_unavailable == "raise":
            raise SyncLockError("could not acquire migration lock within lock_timeout")
        log.warning("sqlmodel_sync: migration lock unavailable; skipping this run")
        plan = Plan(dialect=dialect_wrap.name)
        return SyncResult(
            plan=plan,
            mode="plan" if dry_run else mode,
            dialect=dialect_wrap.name,
            lock_acquired=False,
            warnings=["could not acquire migration lock; another sync may be running"],
        )

    try:
        desired = from_metadata(metadata, sa_dialect, include=include, exclude=exclude)
        db_exclude = list(exclude) + [policy.history_table]
        actual = from_database(conn, sa_dialect, include=include, exclude=db_exclude, schema=schema)
        plan = diff_schema(desired, actual, dialect_wrap, policy)
        finalize_plan(plan, dialect_wrap, policy)
        guard_plan(plan)

        executor = Executor(conn, dialect_wrap, policy, engine=engine)
        result = executor.execute(plan, mode=mode, dry_run=dry_run, on_blocked=on_blocked)

        if mode == "apply" and not dry_run and policy.record_history and result.changed:
            result.history_recorded = record_history(
                conn, policy.history_table, result, app_version=app_version
            )

        if mode == "apply" and not dry_run and policy.verify_after_apply:
            desired2 = from_metadata(metadata, sa_dialect, include=include, exclude=exclude)
            actual2 = from_database(conn, sa_dialect, include=include, exclude=db_exclude, schema=schema)
            plan2 = finalize_plan(diff_schema(desired2, actual2, dialect_wrap, policy), dialect_wrap, policy)
            result.verification_plan = plan2
            remaining = [op for op in plan2.ops if op.status == "pending"]
            if remaining:
                result.warnings.append(
                    f"verification found {len(remaining)} unapplied operation(s): "
                    + "; ".join(op.describe() for op in remaining)
                )

        if result.applied:
            log.info("sqlmodel_sync: %s", result.summary())
        return result
    finally:
        lock.release()
