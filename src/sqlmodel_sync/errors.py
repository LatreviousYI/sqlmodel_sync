"""Exceptions raised by sqlmodel_sync."""

from __future__ import annotations


class SQLModelSyncError(Exception):
    """Base class for all library errors."""


class UnsupportedChangeError(SQLModelSyncError):
    """The dialect cannot apply an operation with plain ALTER statements."""


class SyncExecutionError(SQLModelSyncError):
    """A DDL statement failed while applying a plan."""

    def __init__(self, message: str, *, op=None, result=None):
        super().__init__(message)
        self.op = op
        self.result = result


class SyncBlockedError(SQLModelSyncError):
    """Raised when policy.on_blocked == 'raise' and prechecks block an op."""

    def __init__(self, message: str, *, result=None):
        super().__init__(message)
        self.result = result


class SyncLockError(SQLModelSyncError):
    """Raised when the migration lock could not be acquired."""
