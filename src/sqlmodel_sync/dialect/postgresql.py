"""PostgreSQL DDL dialect."""

from __future__ import annotations

from .base import BaseDialect


class PostgreSQLDialect(BaseDialect):
    name = "postgresql"
    max_identifier_len = 63
    supports_comments = True
    inline_primary_key = False
