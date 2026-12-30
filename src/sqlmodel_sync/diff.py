"""Pure diff engine: (desired IR, actual IR, policy) -> Plan."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace

from .dialect.base import BaseDialect
from .ir import (
    ColumnIR,
    canonical_expr,
    ForeignKeyIR,
    IndexIR,
    SchemaIR,
    TableIR,
)
from .ops import (
    AddCheckOp,
    AddColumnOp,
    AddEnumValueOp,
    AddForeignKeyOp,
    AddUniqueOp,
    AlterColumnOp,
    CreateEnumOp,
    CreateIndexOp,
    CreateTableOp,
    DropCheckOp,
    DropForeignKeyOp,
    DropUniqueOp,
    Level,
    Notice,
    Op,
    Plan,
    RebuildTableOp,
    RenameColumnOp,
    RenameTableOp,
    ReplaceCheckOp,
    ReplaceForeignKeyOp,
    ReplaceIndexOp,
    ReplaceUniqueOp,
    SetTableCommentOp,
    SkippedChange,
)
from .policy import Policy
from .types import compare_types


def schema_fingerprint(schema: SchemaIR) -> str:
    payload = {
        "tables": {
            name: {
                "columns": [
                    [c.name, c.type.rendered, c.nullable, c.default, c.comment, c.primary_key,
                     c.autoincrement, c.identity, c.computed]
                    for c in t.columns
                ],
                "primary_key": list(t.primary_key),
                "indexes": sorted([[i.name, list(i.signature()), i.opaque] for i in t.indexes], key=str),
                "unique_constraints": sorted([[u.name, list(u.signature())] for u in t.unique_constraints], key=str),
                "foreign_keys": sorted([[f.name, list(f.signature())] for f in t.foreign_keys], key=str),
                "check_constraints": sorted([[c.name, list(c.signature())] for c in t.check_constraints], key=str),
                "comment": t.comment,
            }
            for name, t in sorted(schema.tables.items())
        },
        "enums": {name: list(e.values) for name, e in sorted(schema.enums.items())},
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def diff_schema(desired: SchemaIR, actual: SchemaIR, dialect: BaseDialect, policy: Policy | None = None) -> Plan:
    policy = policy or Policy()
    plan = Plan(
        desired_hash=schema_fingerprint(desired),
        actual_hash=schema_fingerprint(actual),
        dialect=dialect.name,
    )

    # ------------------------------------------------------------------ enums
    if dialect.name == "postgresql":
        for ename, de in sorted(desired.enums.items()):
            ae = actual.enums.get(ename)
            if ae is None:
                plan.ops.append(CreateEnumOp(enum=de))
                continue
            for value in de.values:
                if value not in ae.values:
                    plan.ops.append(AddEnumValueOp(enum_name=ename, value=value, schema=de.schema))
            removed = [v for v in ae.values if v not in de.values]
            if removed:
                plan.skipped.append(
                    SkippedChange(Level.DESTRUCTIVE, None, f"enum {ename}: remove values {removed}",
                                  "enum values are never removed automatically")
                )
            common_db = [v for v in ae.values if v in de.values]
            common_desired = [v for v in de.values if v in ae.values]
            if common_db != common_desired:
                plan.notices.append(
                    Notice("enum_order",
                           f"enum {ename}: existing value order {common_db} differs from model order "
                           f"{common_desired}; order cannot be changed without recreating the type")
                )

    # ---------------------------------------------------------- table renames
    desired_tables = dict(desired.tables)
    actual_tables = dict(actual.tables)
    table_renames: dict[str, str] = {}
    for tname, dt in sorted(desired_tables.items()):
        old = dt.renamed_from
        if not old:
            continue
        if old in actual_tables and tname not in actual_tables:
            if policy.rename_tables:
                plan.ops.append(RenameTableOp(old_name=old, new_name=tname, level=Level.MODIFY))
                table_renames[old] = tname
                actual_tables[tname] = _rename_table_ir(actual_tables.pop(old), tname)
            else:
                plan.skipped.append(
                    SkippedChange(Level.MODIFY, tname, f"rename table {old} -> {tname}", "rename_tables policy disabled")
                )
        elif old in actual_tables and tname in actual_tables:
            plan.notices.append(
                Notice("rename_conflict", f"both {old!r} and {tname!r} exist; keeping both", table=tname)
            )

    # --------------------------------------------------------- column renames
    column_renames: dict[str, dict[str, str]] = {}
    adjusted_tables: dict[str, TableIR] = dict(actual_tables)
    for tname, dt in sorted(desired_tables.items()):
        at = adjusted_tables.get(tname)
        if at is None:
            continue
        actual_names = set(at.column_names)
        col_map: dict[str, str] = {}
        for dcol in dt.columns:
            old = dcol.renamed_from
            if not old:
                continue
            if old in actual_names and dcol.name not in actual_names:
                if policy.allow_renames:
                    plan.ops.append(
                        RenameColumnOp(table_name=tname, old_name=old, new_name=dcol.name, level=Level.MODIFY)
                    )
                    col_map[old] = dcol.name
                    actual_names.discard(old)
                    actual_names.add(dcol.name)
                else:
                    plan.skipped.append(
                        SkippedChange(Level.MODIFY, tname, f"rename column {old} -> {dcol.name}",
                                      "allow_renames policy disabled")
                    )
            elif old in actual_names and dcol.name in actual_names:
                plan.notices.append(
                    Notice("rename_conflict", f"both {old!r} and {dcol.name!r} exist; keeping both", table=tname)
                )
        if col_map:
            column_renames[tname] = col_map
            adjusted_tables[tname] = _adjust_table_for_column_renames(at, col_map)

    # ------------------------------------------------------------ new tables
    new_names = [t for t in desired_tables if t not in actual_tables]
    order, cyclic = _topo_order_new_tables({t: desired_tables[t] for t in new_names})
    for tname in order:
        dt = desired_tables[tname]
        skip_sigs: list[tuple] = []
        deferred_fks: list[ForeignKeyIR] = []
        for fk in dt.foreign_keys:
            if not _fk_target_exists(fk, desired_tables, actual_tables, new_names):
                skip_sigs.append(fk.signature())
                plan.skipped.append(
                    SkippedChange(Level.ADD, tname, f"foreign key {fk.columns} -> {fk.ref_table}({fk.ref_columns})",
                                  "referenced table/columns not found in metadata or database "
                                  "(include the referenced model)")
                )
                continue
            if not _can_inline_new_table_fk(
                tname, fk, dialect.name, desired_tables, actual_tables, new_names, cyclic
            ):
                skip_sigs.append(fk.signature())
                deferred_fks.append(fk)
        if not policy.create_tables:
            plan.skipped.append(
                SkippedChange(Level.ADD, tname, f"create table {tname}", "create_tables policy disabled")
            )
            continue
        plan.ops.append(
            CreateTableOp(table=dt, skip_foreign_keys=tuple(skip_sigs), level=Level.ADD, table_is_new=True)
        )
        for fk in deferred_fks:
            plan.ops.append(AddForeignKeyOp(table_name=tname, fk=fk, level=Level.ADD, table_is_new=True))
        for idx in dt.indexes:
            reason = _index_unsupported(idx, dialect)
            if reason is not None:
                plan.skipped.append(SkippedChange(Level.ADD, tname, f"index {idx.name}", reason))
                continue
            if policy.create_indexes:
                plan.ops.append(CreateIndexOp(table_name=tname, index=idx, level=Level.ADD, table_is_new=True))
            else:
                plan.skipped.append(
                    SkippedChange(Level.ADD, tname, f"create index {idx.name}", "create_indexes policy disabled")
                )

    # ------------------------------------------------------- removed tables
    for tname in sorted(actual_tables):
        if tname not in desired_tables:
            plan.skipped.append(
                SkippedChange(Level.DESTRUCTIVE, tname, f"table {tname} exists in database but not in model",
                              "tables are never dropped automatically")
            )

    # ------------------------------------------------------- existing tables
    for tname, dt in sorted(desired_tables.items()):
        at_adj = adjusted_tables.get(tname)
        if at_adj is None:
            continue
        _diff_existing_table(
            plan, tname, dt, at_adj, dialect, policy,
            table_renames, column_renames, desired_tables, actual_tables, new_names,
        )
    return plan


# ---------------------------------------------------------------------------
# Existing table diff
# ---------------------------------------------------------------------------

def _diff_existing_table(
    plan: Plan,
    tname: str,
    dt: TableIR,
    at: TableIR,
    dialect: BaseDialect,
    policy: Policy,
    table_renames: dict[str, str],
    column_renames: dict[str, dict[str, str]],
    desired_tables: dict[str, TableIR],
    actual_tables: dict[str, TableIR],
    new_names: list[str],
) -> None:
    table_ops: list[Op] = []
    skips: list[SkippedChange] = []
    notices: list[Notice] = []
    rebuild_changes: list[str] = []
    relax_in_rebuild = False
    is_sqlite = dialect.name == "sqlite"

    # --- primary key ------------------------------------------------------
    if tuple(at.primary_key) != tuple(dt.primary_key):
        skips.append(
            SkippedChange(
                Level.DESTRUCTIVE, tname,
                f"primary key {list(at.primary_key)} -> {list(dt.primary_key)}",
                "primary key changes are never applied automatically",
            )
        )

    # --- columns ----------------------------------------------------------
    desired_col_names = set(dt.column_names)
    for dcol in dt.columns:
        acol = at.column(dcol.name)
        if acol is None:
            if not policy.add_columns:
                skips.append(SkippedChange(Level.ADD, tname, f"add column {dcol.name}", "add_columns policy disabled"))
                continue
            if is_sqlite and dcol.default is not None and not _sqlite_constant_default(dcol.default):
                if policy.sqlite_rebuild_tables:
                    rebuild_changes.append(f"add column {dcol.name}")
                else:
                    skips.append(
                        SkippedChange(
                            Level.ADD, tname,
                            f"add column {dcol.name} with non-constant default {dcol.default}",
                            "SQLite ADD COLUMN requires a constant default (enable sqlite_rebuild_tables=True)",
                        )
                    )
                continue
            table_ops.append(AddColumnOp(table_name=tname, column=dcol, level=Level.ADD))
            continue

        changes, type_kind, col_skips, col_notices = _diff_column(tname, acol, dcol, dialect, policy)
        skips.extend(col_skips)
        notices.extend(col_notices)
        if not changes:
            continue

        # Only carry allowed changes into the target column: MySQL MODIFY COLUMN
        # restates the full definition, so skipped attributes must stay equal
        # to their current values.
        effective = dcol
        if "type" not in changes:
            effective = replace(effective, type=acol.type, cast_expr=None)
        else:
            cast_expr = dcol.cast_expr or policy.casts.get(f"{tname}.{dcol.name}")
            if cast_expr:
                effective = replace(effective, cast_expr=cast_expr)
        if "nullable_tighten" not in changes and "nullable_relax" not in changes:
            effective = replace(effective, nullable=acol.nullable)
        if "set_default" not in changes and "drop_default" not in changes:
            effective = replace(effective, default=acol.default)
        if "comment" not in changes:
            effective = replace(effective, comment=acol.comment)
        if canonical_expr(acol.computed) != canonical_expr(dcol.computed):
            effective = replace(effective, computed=acol.computed)
        if acol.identity != dcol.identity:
            effective = replace(effective, identity=acol.identity, autoincrement=acol.autoincrement)

        changes_tuple = tuple(changes)
        if is_sqlite:
            if policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"alter column {dcol.name} ({', '.join(changes_tuple)})")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname,
                        f"alter column {dcol.name} ({', '.join(changes_tuple)})",
                        "SQLite cannot ALTER COLUMN; enable sqlite_rebuild_tables=True",
                    )
                )
            continue
        table_ops.append(
            AlterColumnOp(
                table_name=tname, old_column=acol, new_column=effective,
                changes=changes_tuple, type_kind=type_kind, level=Level.MODIFY,
            )
        )

    for acol in at.columns:
        if acol.name not in desired_col_names:
            skips.append(
                SkippedChange(
                    Level.DESTRUCTIVE, tname,
                    f"column {acol.name} exists in database but not in model",
                    "columns are never dropped automatically",
                )
            )

    # --- unique constraints (before indexes: they cross-satisfy each other)
    matched_idx: set[int] = set()
    matched_uq: set[int] = set()
    actual_unique_index_sigs = {
        tuple(sorted(i.column_names))
        for i in at.indexes
        if i.unique and not i.opaque and i.column_names is not None and i.where is None and i.using is None
    }
    for duq in dt.unique_constraints:
        found = next((i for i, au in enumerate(at.unique_constraints) if au.signature() == duq.signature()), None)
        if found is not None:
            matched_uq.add(found)
            continue
        if duq.signature() in actual_unique_index_sigs:
            for i, ai in enumerate(at.indexes):
                if (ai.unique and not ai.opaque and ai.column_names is not None
                        and tuple(sorted(ai.column_names)) == duq.signature()
                        and ai.where is None and ai.using is None):
                    matched_idx.add(i)
            continue
        by_name = next((i for i, au in enumerate(at.unique_constraints) if duq.name and au.name == duq.name), None)
        if by_name is not None:
            old_uq = at.unique_constraints[by_name]
            matched_uq.add(by_name)
            if policy.replace_named_constraints and old_uq.name and not is_sqlite:
                table_ops.append(
                    ReplaceUniqueOp(table_name=tname, old_constraint=old_uq, new_constraint=duq, level=Level.EXPLICIT)
                )
            elif is_sqlite and policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"replace unique {duq.name}")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, f"unique constraint {duq.name} definition changed",
                        "enable replace_named_constraints=True and name the constraint explicitly"
                        if not is_sqlite
                        else "SQLite cannot modify constraints (enable sqlite_rebuild_tables=True)",
                    )
                )
            continue
        if not policy.add_constraints:
            skips.append(
                SkippedChange(Level.ADD, tname, f"add unique ({', '.join(duq.columns)})", "add_constraints policy disabled")
            )
            continue
        if is_sqlite:
            if policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"add unique ({', '.join(duq.columns)})")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, f"add unique ({', '.join(duq.columns)})",
                        "SQLite cannot ADD CONSTRAINT on an existing table; enable sqlite_rebuild_tables=True",
                    )
                )
            continue
        table_ops.append(AddUniqueOp(table_name=tname, constraint=duq, level=Level.ADD))

    # --- indexes ----------------------------------------------------------
    for didx in dt.indexes:
        reason = _index_unsupported(didx, dialect)
        if reason is not None:
            skips.append(SkippedChange(Level.ADD, tname, f"index {didx.name}", reason))
            continue
        if (didx.unique and not didx.opaque and didx.column_names is not None
                and didx.where is None and didx.using is None):
            uq_match = next(
                (i for i, au in enumerate(at.unique_constraints)
                 if au.signature() == tuple(sorted(didx.column_names))),
                None,
            )
            if uq_match is not None:
                matched_uq.add(uq_match)
                continue

        by_name = next((i for i, ai in enumerate(at.indexes) if didx.name and ai.name == didx.name), None)
        if by_name is not None and at.indexes[by_name].opaque:
            matched_idx.add(by_name)
            continue

        # Prefer an exact name + signature match before falling back to a
        # signature-only match, and never match an actual index that another
        # desired index has already consumed (e.g. MySQL where DESC is ignored
        # and a plain index + a DESC index on the same column coexist).
        if (
            by_name is not None
            and not at.indexes[by_name].opaque
            and at.indexes[by_name].signature() == didx.signature()
        ):
            matched_idx.add(by_name)
            continue

        same_sig = next(
            (
                i
                for i, ai in enumerate(at.indexes)
                if i not in matched_idx and not ai.opaque and ai.signature() == didx.signature()
            ),
            None,
        )
        if same_sig is not None:
            matched_idx.add(same_sig)
            continue

        if by_name is not None:
            old_idx = at.indexes[by_name]
            matched_idx.add(by_name)
            if policy.replace_named_indexes and didx.name:
                table_ops.append(
                    ReplaceIndexOp(table_name=tname, old_index=old_idx, new_index=didx, level=Level.EXPLICIT)
                )
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, f"index {didx.name} definition changed",
                        "enable replace_named_indexes=True and name the index explicitly",
                    )
                )
            continue

        if not policy.create_indexes:
            skips.append(SkippedChange(Level.ADD, tname, f"create index {didx.name}", "create_indexes policy disabled"))
            continue
        table_ops.append(CreateIndexOp(table_name=tname, index=didx, level=Level.ADD))

    for i, ai in enumerate(at.indexes):
        if i in matched_idx:
            continue
        if dialect.name == "mysql" and _looks_like_mysql_fk_index(ai, at):
            notices.append(
                Notice("implicit_index", f"index {ai.name} looks like an index auto-created for a foreign key; ignored",
                       table=tname)
            )
            continue
        skips.append(
            SkippedChange(
                Level.DESTRUCTIVE, tname, f"index {ai.name} exists in database but not in model",
                "indexes are never dropped automatically",
            )
        )

    for i, au in enumerate(at.unique_constraints):
        if i in matched_uq:
            continue
        desc = f"unique constraint {au.name or au.columns} exists in database but not in model"
        if policy.allow_relax_constraints:
            if is_sqlite:
                if policy.sqlite_rebuild_tables:
                    rebuild_changes.append(f"drop unique {au.name or au.columns}")
                    relax_in_rebuild = True
                else:
                    skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                               "SQLite requires sqlite_rebuild_tables=True to relax constraints"))
            elif au.name:
                table_ops.append(DropUniqueOp(table_name=tname, constraint=au, level=Level.EXPLICIT))
            else:
                skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                           "constraint has no explicit name; cannot drop automatically"))
            continue
        skips.append(
            SkippedChange(Level.DESTRUCTIVE, tname, desc, "constraints are never dropped automatically")
        )

    # --- foreign keys -----------------------------------------------------
    mapped_fks = [(i, _map_fk(afk, table_renames, column_renames)) for i, afk in enumerate(at.foreign_keys)]
    matched_fk: set[int] = set()
    for dfk in dt.foreign_keys:
        found = next((i for i, afk in mapped_fks if afk.signature() == dfk.signature()), None)
        if found is not None:
            matched_fk.add(found)
            continue
        by_name = next((i for i, afk in mapped_fks if dfk.name and afk.name == dfk.name), None)
        same_cols = next(
            (
                i for i, afk in mapped_fks
                if afk.columns == dfk.columns and afk.ref_table == dfk.ref_table
                and afk.ref_columns == dfk.ref_columns
            ),
            None,
        )
        candidate = by_name if by_name is not None else same_cols
        if candidate is not None:
            old_fk = mapped_fks[candidate][1]
            matched_fk.add(candidate)
            if policy.replace_named_constraints and old_fk.name and not is_sqlite:
                table_ops.append(
                    ReplaceForeignKeyOp(
                        table_name=tname, old_fk=old_fk, new_fk=dfk, level=Level.EXPLICIT
                    )
                )
            elif is_sqlite and policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"replace foreign key {dfk.columns}")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname,
                        f"foreign key {dfk.columns} -> {dfk.ref_table}({dfk.ref_columns}) changed",
                        "enable replace_named_constraints=True and name the constraint explicitly"
                        if not is_sqlite
                        else "SQLite cannot modify constraints (enable sqlite_rebuild_tables=True)",
                    )
                )
            continue

        if not _fk_target_exists(dfk, desired_tables, actual_tables, new_names):
            skips.append(
                SkippedChange(
                    Level.ADD, tname,
                    f"foreign key {dfk.columns} -> {dfk.ref_table}({dfk.ref_columns})",
                    "referenced table/columns not found in metadata or database",
                )
            )
            continue
        if not policy.add_constraints:
            skips.append(
                SkippedChange(Level.ADD, tname, f"add foreign key {dfk.columns}", "add_constraints policy disabled")
            )
            continue
        if is_sqlite:
            if policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"add foreign key {dfk.columns} -> {dfk.ref_table}")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname,
                        f"add foreign key {dfk.columns} -> {dfk.ref_table}({dfk.ref_columns})",
                        "SQLite cannot ADD CONSTRAINT on an existing table; enable sqlite_rebuild_tables=True",
                    )
                )
            continue
        table_ops.append(AddForeignKeyOp(table_name=tname, fk=dfk, level=Level.ADD))

    for i, afk in mapped_fks:
        if i in matched_fk:
            continue
        desc = f"foreign key {afk.columns} -> {afk.ref_table}({afk.ref_columns}) exists in database but not in model"
        if policy.allow_relax_constraints:
            if is_sqlite:
                if policy.sqlite_rebuild_tables:
                    rebuild_changes.append(f"drop foreign key {afk.columns} -> {afk.ref_table}")
                    relax_in_rebuild = True
                else:
                    skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                               "SQLite requires sqlite_rebuild_tables=True to relax constraints"))
            elif afk.name:
                table_ops.append(DropForeignKeyOp(table_name=tname, fk=afk, level=Level.EXPLICIT))
            else:
                skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                           "constraint has no explicit name; cannot drop automatically"))
            continue
        skips.append(
            SkippedChange(Level.DESTRUCTIVE, tname, desc, "constraints are never dropped automatically")
        )

    # --- check constraints ------------------------------------------------
    matched_ck: set[int] = set()
    for dck in dt.check_constraints:
        found = next(
            (i for i, ack in enumerate(at.check_constraints) if ack.signature() == dck.signature()), None
        )
        if found is not None:
            matched_ck.add(found)
            continue
        by_name = next(
            (i for i, ack in enumerate(at.check_constraints) if dck.name and ack.name == dck.name), None
        )
        if by_name is not None:
            old_ck = at.check_constraints[by_name]
            matched_ck.add(by_name)
            if policy.replace_named_constraints and old_ck.name and not is_sqlite:
                table_ops.append(
                    ReplaceCheckOp(table_name=tname, old_check=old_ck, new_check=dck, level=Level.EXPLICIT)
                )
            elif is_sqlite and policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"replace check {dck.name}")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, f"check constraint {dck.name} changed",
                        "enable replace_named_constraints=True and name the constraint explicitly"
                        if not is_sqlite
                        else "SQLite cannot modify constraints (enable sqlite_rebuild_tables=True)",
                    )
                )
            continue
        if not policy.add_constraints:
            skips.append(
                SkippedChange(Level.ADD, tname, f"add check ({dck.sqltext})", "add_constraints policy disabled")
            )
            continue
        if is_sqlite:
            if policy.sqlite_rebuild_tables:
                rebuild_changes.append(f"add check ({dck.sqltext})")
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, f"add check ({dck.sqltext})",
                        "SQLite cannot ADD CONSTRAINT on an existing table; enable sqlite_rebuild_tables=True",
                    )
                )
            continue
        table_ops.append(AddCheckOp(table_name=tname, check=dck, level=Level.ADD))

    for i, ack in enumerate(at.check_constraints):
        if i in matched_ck:
            continue
        desc = f"check constraint {ack.name or ack.sqltext} exists in database but not in model"
        if policy.allow_relax_constraints:
            if is_sqlite:
                if policy.sqlite_rebuild_tables:
                    rebuild_changes.append(f"drop check {ack.name or ack.sqltext}")
                    relax_in_rebuild = True
                else:
                    skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                               "SQLite requires sqlite_rebuild_tables=True to relax constraints"))
            elif ack.name:
                table_ops.append(DropCheckOp(table_name=tname, check=ack, level=Level.EXPLICIT))
            else:
                skips.append(SkippedChange(Level.EXPLICIT, tname, desc,
                                           "constraint has no explicit name; cannot drop automatically"))
            continue
        skips.append(
            SkippedChange(Level.DESTRUCTIVE, tname, desc, "constraints are never dropped automatically")
        )

    # --- table comment ----------------------------------------------------
    if dialect.supports_comments and (at.comment or None) != (dt.comment or None):
        if policy.modify_columns:
            table_ops.append(SetTableCommentOp(table_name=tname, comment=dt.comment, level=Level.MODIFY))
        else:
            skips.append(
                SkippedChange(Level.MODIFY, tname, "table comment changed", "modify_columns policy disabled")
            )

    # --- SQLite rebuild consolidation ------------------------------------
    if rebuild_changes and is_sqlite and policy.sqlite_rebuild_tables:
        keep = [op for op in table_ops if isinstance(op, RenameColumnOp)]
        desired_for_rebuild = _with_policy_casts(dt, tname, policy)
        table_ops = [
            *keep,
            RebuildTableOp(
                table_name=tname,
                desired_table=desired_for_rebuild,
                actual_table=at,
                changes=tuple(rebuild_changes),
                drop_extra_constraints=relax_in_rebuild,
                level=Level.EXPLICIT,
            ),
        ]

    plan.ops.extend(table_ops)
    plan.skipped.extend(skips)
    plan.notices.extend(notices)



def _can_inline_new_table_fk(
    table_name: str,
    fk: ForeignKeyIR,
    dialect_name: str,
    desired_tables: dict[str, TableIR],
    actual_tables: dict[str, TableIR],
    new_names: list[str],
    cyclic: set[str],
) -> bool:
    """Whether a FK can safely be emitted inside the new table's CREATE TABLE.

    The foreign key can only be inlined when the referenced columns are already
    backed by a unique key that exists *before* the FK is checked:

    * MySQL: always defer FKs for newly created tables.  MySQL validates the
      referenced key during CREATE TABLE, but a referenced column whose
      uniqueness comes from a separate unique index (``Field(unique=True,
      index=True)`` -> CREATE UNIQUE INDEX later in the plan) has no index yet.
      Deferring all new-table FKs to AddForeignKeyOp lets the planner create
      every table, index and unique constraint first.  This also covers
      self-references to a separate unique index and half-migrated retries.
    * PostgreSQL: defer cyclic FKs, and any FK whose target is not covered by an
      inlined PRIMARY KEY / UNIQUE constraint (or an already existing unique
      constraint/index on an existing target table).  FKs to an inlined PK or
      UNIQUE constraint remain inline as before.
    * SQLite: allows forward references; keep existing inline behaviour.
    """
    if dialect_name == "sqlite":
        return True
    if dialect_name in ("mysql", "mariadb"):
        return False

    if dialect_name == "postgresql":
        if fk.ref_table != table_name and fk.ref_table in cyclic:
            return False
        ref_cols = tuple(fk.ref_columns)
        if fk.ref_table in new_names:
            target = desired_tables.get(fk.ref_table)
            if target is None:
                return False
            if tuple(target.primary_key) == ref_cols:
                return True
            return any(tuple(u.columns) == ref_cols for u in target.unique_constraints)
        target = actual_tables.get(fk.ref_table)
        if target is None:
            return False
        if tuple(target.primary_key) == ref_cols:
            return True
        if any(tuple(u.columns) == ref_cols for u in target.unique_constraints):
            return True
        return any(
            idx.unique
            and not idx.opaque
            and idx.column_names is not None
            and tuple(idx.column_names) == ref_cols
            and idx.where is None
            and idx.using is None
            for idx in target.indexes
        )
    return True


# ---------------------------------------------------------------------------
# Column diff
# ---------------------------------------------------------------------------

def _diff_column(
    tname: str,
    acol: ColumnIR,
    dcol: ColumnIR,
    dialect: BaseDialect,
    policy: Policy,
) -> tuple[list[str], str | None, list[SkippedChange], list[Notice]]:
    changes: list[str] = []
    type_kind: str | None = None
    skips: list[SkippedChange] = []
    notices: list[Notice] = []

    if not policy.modify_columns:
        def _relevant(c: ColumnIR) -> tuple:
            return (
                c.name, c.type.rendered, c.nullable, c.default, c.comment, c.primary_key,
                c.autoincrement, c.identity, canonical_expr(c.computed),
            )
        if _relevant(acol) != _relevant(dcol):
            skips.append(
                SkippedChange(Level.MODIFY, tname, f"modify column {dcol.name}", "modify_columns policy disabled")
            )
        return changes, type_kind, skips, notices

    if canonical_expr(acol.computed) != canonical_expr(dcol.computed):
        skips.append(
            SkippedChange(
                Level.DESTRUCTIVE, tname, f"generated column {dcol.name} definition changed",
                "generated columns are not modified automatically",
            )
        )
    if acol.identity != dcol.identity:
        skips.append(
            SkippedChange(
                Level.DESTRUCTIVE, tname, f"identity/auto-increment change on {dcol.name}",
                "identity changes are never applied automatically",
            )
        )

    cmp = compare_types(acol.type, dcol.type)
    if cmp != "equal":
        desc = f"type {acol.type.rendered} -> {dcol.type.rendered} on {dcol.name}"
        if cmp == "widen":
            if policy.allow_widen:
                changes.append("type")
                type_kind = "widen"
            else:
                skips.append(SkippedChange(Level.EXPLICIT, tname, desc, "allow_widen=False"))
        elif cmp == "narrow":
            if policy.allow_narrow:
                changes.append("type")
                type_kind = "narrow"
            else:
                skips.append(
                    SkippedChange(Level.EXPLICIT, tname, desc, "type narrowing requires allow_narrow=True")
                )
        else:
            if policy.allow_cast:
                changes.append("type")
                type_kind = "cast"
            else:
                skips.append(
                    SkippedChange(
                        Level.EXPLICIT, tname, desc,
                        "type conversion requires allow_cast=True (optionally policy.casts)",
                    )
                )

    if not (acol.primary_key or dcol.primary_key):
        if acol.nullable and not dcol.nullable:
            changes.append("nullable_tighten")
        elif not acol.nullable and dcol.nullable:
            changes.append("nullable_relax")

    if (acol.default or None) != (dcol.default or None):
        changes.append("set_default" if dcol.default is not None else "drop_default")

    if dialect.supports_comments and (acol.comment or None) != (dcol.comment or None):
        changes.append("comment")

    return changes, type_kind, skips, notices


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rename_table_ir(table: TableIR, new_name: str) -> TableIR:
    fks = tuple(
        replace(fk, ref_table=new_name) if fk.ref_table == table.name else fk for fk in table.foreign_keys
    )
    return replace(table, name=new_name, foreign_keys=fks)


def _adjust_table_for_column_renames(table: TableIR, col_map: dict[str, str]) -> TableIR:
    def map_name(name: str) -> str:
        return col_map.get(name, name)

    columns = tuple(replace(c, name=map_name(c.name)) for c in table.columns)
    pk = tuple(map_name(c) for c in table.primary_key)
    indexes = []
    for idx in table.indexes:
        elements = tuple(
            map_name(e) if is_col else e for e, is_col in zip(idx.elements, idx.element_is_column)
        )
        indexes.append(replace(idx, elements=elements, include=tuple(map_name(c) for c in idx.include)))
    uqs = tuple(replace(u, columns=tuple(map_name(c) for c in u.columns)) for u in table.unique_constraints)
    fks = []
    for fk in table.foreign_keys:
        local = tuple(map_name(c) for c in fk.columns)
        ref_cols = fk.ref_columns
        if fk.ref_table == table.name:
            ref_cols = tuple(map_name(c) for c in ref_cols)
        fks.append(replace(fk, columns=local, ref_columns=ref_cols))
    return replace(
        table, columns=columns, primary_key=pk, indexes=tuple(indexes),
        unique_constraints=uqs, foreign_keys=tuple(fks),
    )


def _map_fk(
    fk: ForeignKeyIR,
    table_renames: dict[str, str],
    column_renames: dict[str, dict[str, str]],
) -> ForeignKeyIR:
    ref_table = table_renames.get(fk.ref_table, fk.ref_table)
    ref_map = column_renames.get(ref_table, {})
    ref_cols = tuple(ref_map.get(c, c) for c in fk.ref_columns)
    return replace(fk, ref_table=ref_table, ref_columns=ref_cols)


def _fk_target_exists(
    fk: ForeignKeyIR,
    desired_tables: dict[str, TableIR],
    actual_tables: dict[str, TableIR],
    new_names: list[str],
) -> bool:
    target = desired_tables.get(fk.ref_table)
    if target is not None:
        return all(c in target.column_names for c in fk.ref_columns)
    target = actual_tables.get(fk.ref_table)
    if target is not None:
        return all(c in target.column_names for c in fk.ref_columns)
    return False


def _topo_order_new_tables(new_tables: dict[str, TableIR]) -> tuple[list[str], set[str]]:
    deps: dict[str, set[str]] = {}
    for tname, table in new_tables.items():
        deps[tname] = {
            fk.ref_table for fk in table.foreign_keys if fk.ref_table in new_tables and fk.ref_table != tname
        }
    order: list[str] = []
    remaining = set(new_tables)
    while remaining:
        ready = sorted(t for t in remaining if not (deps[t] & remaining))
        if not ready:
            break
        order.extend(ready)
        remaining -= set(ready)
    cyclic = set(remaining)
    order.extend(sorted(cyclic))
    return order, cyclic


def _index_unsupported(idx: IndexIR, dialect: BaseDialect) -> str | None:
    if dialect.name == "mysql" and idx.where:
        return "MySQL does not support partial indexes"
    if dialect.name == "mysql" and idx.include:
        return "MySQL does not support INCLUDE columns"
    if dialect.name == "sqlite" and idx.include:
        return "SQLite does not support INCLUDE columns"
    if dialect.name == "sqlite" and idx.using:
        return "SQLite does not support index access methods"
    return None


def _sqlite_constant_default(sql: str) -> bool:
    s = sql.strip().lower()
    if s in ("null", "true", "false"):
        return True
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s):
        return True
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        inner = s[1:-1]
        return "'" not in inner.replace("''", "")
    return False


def _looks_like_mysql_fk_index(idx: IndexIR, table: TableIR) -> bool:
    if idx.opaque or idx.column_names is None:
        return False
    cols = tuple(idx.column_names)
    for fk in table.foreign_keys:
        if cols == fk.columns or (idx.name and fk.name and idx.name == fk.name):
            return True
        if cols and fk.columns and cols[0] == fk.columns[0]:
            return True
    return False


def _with_policy_casts(table: TableIR, tname: str, policy: Policy) -> TableIR:
    if not policy.casts:
        return table
    cols = []
    for c in table.columns:
        cast_expr = c.cast_expr or policy.casts.get(f"{tname}.{c.name}")
        cols.append(replace(c, cast_expr=cast_expr) if cast_expr else c)
    return replace(table, columns=tuple(cols))
