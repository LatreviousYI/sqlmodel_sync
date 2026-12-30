# Changelog

All notable changes to `sqlmodel-sync` are documented in this file.

## [0.1.3] - 2026-12-30

### Fixed

- **Foreign key creation order for newly created tables**:
  - MySQL: all foreign keys on newly created tables are now deferred out of `CREATE TABLE` and emitted as `AddForeignKeyOp` after every `CreateTableOp`, `CreateIndexOp` and `AddUniqueOp`. This fixes MySQL 6125 when a FK references a column whose unique key is a separate unique index (e.g. `Field(unique=True, index=True)` / `CREATE UNIQUE INDEX ...`), including self-references to a unique index and half-migrated retries.
  - PostgreSQL: cyclic FKs and FKs whose referenced columns are not backed by an inline `PRIMARY KEY` / `UNIQUE` constraint (or an existing unique constraint/index on an existing target table) are deferred the same way; references to inline PK/UNIQUE constraints stay inline.
  - Added MySQL/PostgreSQL DDL unit tests and a live test covering fresh databases and half-migrated databases where the parent table exists but its unique index is missing.

### Changed

- Local suite: 72 passed / 52 skipped (live tests require env vars).
- Real PostgreSQL + MySQL full suite: 119 passed / 5 skipped.

## [0.1.2] - 2026-12-30

### Added

- Manual full-type coverage examples for MySQL/PostgreSQL:
  - `examples/full_types_models.py` + `examples/full_types_manual_test.py` (5 tables covering integer/numeric/float/boolean/string/text/JSON/binary/UUID/enum/date/time types, constraints, indexes, foreign keys and 1:1 / 1:N / M:N relationships).
  - `examples/full_types_models_v2.py` + `examples/full_types_alter_test.py` (31 safe A/M-level attribute changes on the existing tables: length/precision widening, comments, defaults, nullable relax, one new commented column) with reflection and data-preservation checks.
- Real PostgreSQL + MySQL live tests for dialect-specific types, boolean/integer/numeric/float/YEAR/BIT/expression defaults, and expression/partial/DESC/INCLUDE/USING indexes.

### Fixed

- **PostgreSQL**: `Float`/`DOUBLE PRECISION`/`REAL` comparison by storage size (32/64-bit), `DOUBLE` DDL rendered as `DOUBLE PRECISION`, `TIMESTAMP(n)` precision normalization (only precision 6 equals the default), `ADD COLUMN ... COMMENT` now also emits `COMMENT ON COLUMN`, and index reflection for `DESC` (`column_sorting`), expressions (`lower(name::text)` → `lower(name)`), partial `WHERE`, `INCLUDE` and `USING`.
- **MySQL**: type-aware default normalization for BOOLEAN (`'1'`/`'0'` ↔ true/false), INTEGER/DECIMAL/FLOAT, YEAR and BIT; fallback to `information_schema.COLUMNS.COLUMN_DEFAULT` for BIT defaults omitted by SQLAlchemy reflection; expression defaults wrapped in parentheses in DDL; `SET` literal case preserved; unsigned numeric types classified correctly; expression/descending index reflection and same-signature index matching no longer cause false drift; string defaults such as `VARCHAR DEFAULT '123'` keep their quotes; `FLOAT`/`REAL` size follows MySQL semantics (32/64-bit).
- Default normalization split into `normalise_default()` (base expression/cast/time normalization) and `normalise_typed_default()` (boolean/integer/numeric/float/year/bit semantics).

### Changed

- Local suite: 68 passed / 50 skipped (live tests require env vars).
- Real PostgreSQL + MySQL full suite: 113 passed / 5 skipped (dialect-inapplicable live cases).
- README / DESIGN updated with the dialect behavior, manual examples and known limitations.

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
