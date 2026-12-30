# Changelog

All notable changes to `sqlmodel-sync` are documented in this file.

## [Unreleased]

### Fixed

- **Dialect-specific types & defaults audit (real PostgreSQL + MySQL)**
  - PostgreSQL: `FLOAT`/`DOUBLE PRECISION`/`REAL` size comparison (32/64-bit), `DOUBLE` DDL rendering, `TIMESTAMP(n)` precision normalization (only precision 6 equals default), `ADD COLUMN ... COMMENT` now emits `COMMENT ON COLUMN`, index `DESC`/expression/partial (`WHERE`)/`INCLUDE`/`USING` reflection and idempotent matching.
  - MySQL: type-aware default normalization for BOOLEAN (`'1'`/`'0'` ↔ true/false), INTEGER/DECIMAL/FLOAT (`'0'`/`'0.00'`), YEAR and BIT; fallback to `information_schema.COLUMNS` for BIT defaults dropped by SQLAlchemy reflection; expression defaults wrapped in parentheses in DDL; `SET` literal case preserved; unsigned numeric types classified correctly; expression/descending index reflection no longer produces false drift (direction ignored where reflection cannot report it); same-name same-signature index matching no longer consumes another index's slot.
  - Default normalization split into `normalise_default()` + type-aware `normalise_typed_default()`: quoted numeric/boolean string defaults are no longer rendered unquoted (e.g. `VARCHAR DEFAULT '123'` stays quoted).
- Added live tests for PG/MySQL dialect-specific types, boolean/numeric/float/YEAR/BIT/expression defaults, expression/partial/desc/INCLUDE/USING indexes, and add-column comments.

## [0.1.1] - 2026-12-29

### Fixed

- **MySQL CHECK constraints**: reflection returns string literals with charset introducers (`_utf8mb4'admin'`) and different comma/parenthesis spacing. These are now normalized in expression signatures, so unnamed `CHECK (... IN ('a','b'))` constraints are matched on the next sync instead of being re-added with the same deterministic name (which caused MySQL error 3822 `Duplicate check constraint name` during application startup).
- **PostgreSQL CHECK constraints**: PostgreSQL reflects `col IN ('a','b')` as `col::text = ANY (ARRAY[...]::text[])`; this is now normalized back to the equivalent `IN (...)` form so the constraint signature matches on subsequent syncs.
- Treat MySQL error `3822` (duplicate check constraint name) as `already_exists` as a defensive fallback.

### Added

- Regression tests for unnamed `CHECK (... IN (...))` constraints on real MySQL and PostgreSQL, canonical expression normalization tests, and duplicate check-name classification test.

### Changed

- README and `AI_USAGE.md` now clarify when to call `sync_schema` directly, when to use `asyncio.to_thread`, and when to use `async_sync_schema` with an existing `AsyncEngine`.
- Full local suite: 60 passed / 42 skipped (live tests require env vars).
- Full live suite (PostgreSQL + MySQL, 4 async drivers): 97 passed / 5 skipped.

## [0.1.0] - Initial release

### Added

- Additive, lossless schema synchronisation for SQLModel / SQLAlchemy (`sync_schema`, `async_sync_schema`).
- Support for tables, columns, primary keys, unique constraints/indexes, regular/composite/expression/partial indexes, foreign keys (composite, self-referential, cyclic), CHECK constraints, PostgreSQL enums, comments and generated columns.
- Safe column modifications with read-only prechecks: defaults, nullability, type widening/narrowing/casting, explicit renames, comments.
- Risk levels A/M/X/D, DDL guard, database advisory locks, audit history table (`_sqlmodel_sync_log`), optional post-apply verification, SQLite transactional table rebuild (opt-in), PostgreSQL `NOT VALID`/`CONCURRENTLY`, MySQL full-definition `MODIFY COLUMN`.
- AI usage guide (`AI_USAGE.md`), `llms.txt`, manual real-table demo (`examples/manual_create_tables.py`).
