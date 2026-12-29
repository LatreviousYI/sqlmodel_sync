"""Dialect factory."""

from __future__ import annotations

from sqlalchemy.engine import Dialect as SADialect

from .base import BaseDialect, RebuildPlan
from .mysql import MySQLDialect
from .postgresql import PostgreSQLDialect
from .sqlite import SQLiteDialect


def get_dialect(sa_dialect: SADialect) -> BaseDialect:
    name = sa_dialect.name
    if name == "postgresql":
        return PostgreSQLDialect(sa_dialect)
    if name in ("mysql", "mariadb"):
        return MySQLDialect(sa_dialect)
    if name == "sqlite":
        return SQLiteDialect(sa_dialect)
    return BaseDialect(sa_dialect)


__all__ = [
    "BaseDialect",
    "MySQLDialect",
    "PostgreSQLDialect",
    "SQLiteDialect",
    "RebuildPlan",
    "get_dialect",
]
