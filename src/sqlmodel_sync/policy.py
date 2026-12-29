"""Synchronisation policy: every switch that allows a non-additive change."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class Policy:
    # --- additions -----------------------------------------------------
    create_tables: bool = True
    add_columns: bool = True
    create_indexes: bool = True
    add_constraints: bool = True

    # --- column modification ------------------------------------------
    modify_columns: bool = True
    allow_widen: bool = True
    allow_narrow: bool = False
    allow_cast: bool = False
    #: explicit USING expressions: ``{"table.column": "expr"}``
    casts: dict[str, str] = field(default_factory=dict)
    allow_renames: bool = True
    rename_tables: bool = True

    # --- index / constraint replacement -------------------------------
    replace_named_indexes: bool = False
    replace_named_constraints: bool = False
    allow_relax_constraints: bool = False

    # --- database specific --------------------------------------------
    sqlite_rebuild_tables: bool = False
    pg_create_index_concurrently: bool = False
    pg_create_unique_constraint_concurrently: bool = False
    pg_add_constraint_not_valid: bool = True
    pg_validate_new_constraints: bool = False

    # --- expensive operations -----------------------------------------
    max_rows_for_rewrite: int = 500_000
    allow_expensive: bool = False

    # --- execution -----------------------------------------------------
    lock_timeout: float = 5.0
    #: session lock timeout for DDL statements (None disables)
    db_lock_timeout: float | None = 5.0
    #: PostgreSQL statement_timeout in seconds (None disables)
    statement_timeout: float | None = None
    on_lock_unavailable: Literal["skip", "raise"] = "skip"
    on_blocked: Literal["skip", "raise"] = "skip"
    record_history: bool = True
    history_table: str = "_sqlmodel_sync_log"
    verify_after_apply: bool = False
    max_block_sample: int = 3
