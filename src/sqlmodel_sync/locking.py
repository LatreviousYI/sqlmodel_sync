"""Database-level advisory locks to serialise concurrent syncs."""

from __future__ import annotations

import hashlib
import os
import threading
import time

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from .errors import SyncLockError

_SQLITE_LOCKS: dict[str, threading.Lock] = {}
_SQLITE_LOCKS_GUARD = threading.Lock()


class MigrationLock:
    """Session-level lock held for the duration of one synchronisation."""

    def __init__(
        self,
        conn: Connection,
        dialect_name: str,
        *,
        key: str = "default",
        timeout: float = 5.0,
        retry_interval: float = 0.2,
    ):
        self.conn = conn
        self.dialect_name = dialect_name
        self.key = key
        self.timeout = float(timeout)
        self.retry_interval = float(retry_interval)
        self.acquired = False
        self._thread_lock: threading.Lock | None = None
        self._file_handle = None
        self._lock_name = "sqlmodel_sync:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:32]
        self._pg_keys = self._pg_lock_keys(key)

    @staticmethod
    def _pg_lock_keys(key: str) -> tuple[int, int]:
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        k1 = int.from_bytes(digest[:4], "big", signed=True)
        k2 = int.from_bytes(digest[4:8], "big", signed=True)
        return k1, k2

    def acquire(self) -> bool:
        if self.acquired:
            return True
        deadline = time.monotonic() + self.timeout
        if self.dialect_name == "postgresql":
            while True:
                try:
                    got = self.conn.execute(
                        text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                        {"k1": self._pg_keys[0], "k2": self._pg_keys[1]},
                    ).scalar()
                except SQLAlchemyError as exc:  # pragma: no cover - defensive
                    raise SyncLockError(f"failed to acquire PostgreSQL advisory lock: {exc}") from exc
                if got:
                    self.acquired = True
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(self.retry_interval)
        if self.dialect_name in ("mysql", "mariadb"):
            wait = max(0, int(round(self.timeout)))
            try:
                res = self.conn.execute(
                    text("SELECT GET_LOCK(:name, :wait)"), {"name": self._lock_name, "wait": wait}
                ).scalar()
            except SQLAlchemyError as exc:  # pragma: no cover - defensive
                raise SyncLockError(f"failed to acquire MySQL GET_LOCK: {exc}") from exc
            if int(res or 0) == 1:
                self.acquired = True
                return True
            return False
        if self.dialect_name == "sqlite":
            return self._acquire_sqlite(deadline)
        # Unknown dialect: best-effort in-process lock.
        return self._acquire_thread_lock(deadline)

    def _acquire_thread_lock(self, deadline: float) -> bool:
        with _SQLITE_LOCKS_GUARD:
            lock = _SQLITE_LOCKS.setdefault(self.key, threading.Lock())
        if lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            self._thread_lock = lock
            self.acquired = True
            return True
        return False

    def _acquire_sqlite(self, deadline: float) -> bool:
        db_path = None
        try:
            db_path = self.conn.engine.url.database
        except Exception:
            db_path = None
        if not db_path or db_path == ":memory:" or str(db_path).startswith("file:"):
            return self._acquire_thread_lock(deadline)

        lock_path = os.path.abspath(str(db_path)) + ".sqlmodel_sync.lock"
        try:
            fh = open(lock_path, "a+b")
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
        except OSError:
            return self._acquire_thread_lock(deadline)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._file_handle = fh
                self.acquired = True
                return True
            except OSError:
                if time.monotonic() >= deadline:
                    fh.close()
                    return False
                time.sleep(self.retry_interval)

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            if self.dialect_name == "postgresql":
                try:
                    self.conn.execute(
                        text("SELECT pg_advisory_unlock(:k1, :k2)"),
                        {"k1": self._pg_keys[0], "k2": self._pg_keys[1]},
                    )
                    self.conn.commit()
                except Exception:  # pragma: no cover - connection already gone
                    pass
            elif self.dialect_name in ("mysql", "mariadb"):
                try:
                    self.conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": self._lock_name})
                except Exception:  # pragma: no cover
                    pass
            elif self._file_handle is not None:
                fh = self._file_handle
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                finally:
                    fh.close()
                    self._file_handle = None
            elif self._thread_lock is not None:
                self._thread_lock.release()
                self._thread_lock = None
        finally:
            self.acquired = False
