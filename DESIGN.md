# sqlmodel-sync 设计文档

## 1. 目标与不变量

`sqlmodel-sync` 把 SQLModel/SQLAlchemy 的 `MetaData` 当作期望状态（desired），把数据库 catalog 当作实际状态（actual），生成并执行一个**只增、无损**的计划。

必须始终成立的不变量：

1. **不丢数据**：不存在生成 `DROP COLUMN` / `DROP TABLE`（SQLite 事务重建的内部步骤除外）/ `TRUNCATE` / `DELETE FROM` 的代码路径。
2. **不猜改名**：表/列改名只能由模型元数据 `info={"sync": {"renamed_from": "..."}}` 显式声明；否则按新增 + 旧对象保留处理。
3. **修改必须先证明无损**：所有修改操作在应用前运行只读预检；有违规数据时标记为 `BLOCKED`，默认跳过并继续其它安全操作。
4. **期望状态收敛、幂等**：每次 `sync_schema()` 都重新计算完整差异；失败后重跑会从中断处继续收敛。
5. **白名单 + 兜底断言**：diff 只构造增量/无损操作对象；`guard` 对每条最终 SQL 再做一次禁用关键字断言。
6. **多实例并发安全**：通过数据库级互斥锁串行化；后到者在锁内重新反射、重新 diff。

## 2. 架构

```
SQLModel/SQLAlchemy MetaData ─► desired.from_metadata ─┐
                                                       ├─► SchemaIR(desired) ─┐
数据库 catalog ────────────────► introspect.from_database ─► SchemaIR(actual) ─┤
                                                                               ▼
                               diff.diff_schema(desired, actual, dialect, policy)
                                                                               ▼
                                                        planner.finalize_plan
                                         （方言渲染 SQL、按依赖排序、生成预检 SQL）
                                                                               ▼
                                                         guard.guard_plan（禁用词断言）
                                                                               ▼
                executor.Executor：加锁 → 预检（只读）→ 执行 → 幂等分类 → history/verify
```

| 模块 | 职责 |
|---|---|
| `ir.py` | 不可变中间表示：`SchemaIR / TableIR / ColumnIR / IndexIR / UniqueConstraintIR / ForeignKeyIR / CheckConstraintIR / EnumIR / TypeInfo`，以及表达式/外键动作规范化 |
| `types.py` | 方言类型归一化与比较（equal/widen/narrow/cast）、server default 归一化 |
| `desired.py` | 从 `MetaData` 提取 IR；直接读 `Table.__table__`，兼容 SQLModel 的 `Field(index/unique/foreign_key/max_length/sa_column/info)` |
| `introspect.py` | 通过 SQLAlchemy `Inspector` + 方言 catalog 查询反射为 IR；处理约束背后索引去重、SQLite 表达式索引、PG enum |
| `diff.py` | 纯函数 diff：表/列/索引/唯一/FK/CHECK/枚举/注释；产出 `Plan(ops, skipped, notices)` |
| `planner.py` | 稳定排序操作、渲染 SQL、挂载预检、把无法渲染的操作降级为 `skipped` |
| `precheck.py` | 生成只读预检 SQL 并执行；失败标记 `blocked` 并抓取样本行 |
| `guard.py` | 独立 DDL 关键字守卫 |
| `dialect/` | `base.py`（PG 风格通用 DDL）、`postgresql.py`、`mysql.py`、`sqlite.py`（含事务重建） |
| `executor.py` | 执行计划：PG 事务/autocommit 切换、MySQL 顺序执行、SQLite 重建、already-exists 幂等分类、会话超时 |
| `locking.py` | `MigrationLock`：PG advisory lock / MySQL GET_LOCK / SQLite 文件锁 / 线程锁 |
| `history.py` | `_sqlmodel_sync_log` 审计表 |
| `api.py` | `sync_schema()`、`async_sync_schema()`：复用用户传入的 Engine / AsyncEngine（不新建驱动），连接管理、锁、反射、diff、执行、校验、历史 |
| `result.py` | `SyncResult`：applied/already_exists/blocked/skipped/notices/warnings + 摘要/explain/to_sql/raise_for_blocked |

### 驱动复用约束

- `src/sqlmodel_sync` 不 import 任何数据库驱动；运行时依赖只有 `sqlalchemy`、`sqlmodel`。
- 同步接口只接收用户已有的 `Engine` / `Connection`；异步接口只接收用户已有的 `AsyncEngine`，内部 `await aconn.run_sync(...)` 复用该引擎的方言与连接池。库不接受 DSN 字符串，也不调用 `create_engine()`。
- 逻辑分支只看 `conn.dialect.name`（`postgresql` / `mysql` / `sqlite`），不区分具体驱动；驱动差异（参数风格、async 适配、类型 strictness）由 SQLAlchemy 方言层吸收，本库只处理已经过实测的通用行为（例如 PostgreSQL history 参数传 `datetime` 对象以兼容 psycopg 与 asyncpg）。
- live 测试驱动（psycopg/asyncpg/pymysql/aiomysql/asyncmy/aiosqlite）只存在于 `tests/` 与 `live` extra，不进入 wheel 的运行时依赖。

## 3. IR 与归一化

- `ColumnIR`：`name, TypeInfo, nullable, default(规范化后的 server default), comment, primary_key, autoincrement, identity, computed, renamed_from, cast_expr, raw`。
- `IndexIR`：`name, elements, element_is_column, unique, where, using, include, explicit_name, opaque, raw_sql`。
  - `elements` 中普通列存列名，表达式存**去掉表限定**后的 SQL 文本（如 `lower(name)`、`name DESC`）。
  - 签名 `(elements with kind, unique, where, using, include)` 用于跨名称匹配；opaque（SQLite 表达式索引）只按名称匹配。
- `UniqueConstraintIR`：`name, columns`；签名是排序列集合（列顺序对唯一性无语义影响）。
- `ForeignKeyIR`：`name, columns, ref_table, ref_columns, ref_schema, ondelete, onupdate, deferrable, initially, match`；非 PG 方言忽略 `deferrable/initially/match`（反射不可靠且 MySQL 不支持）。
- `CheckConstraintIR`：`name, sqltext`；签名用规范化表达式（去外层括号、压缩空白、引号外小写、去标识符引号）。
- `TableIR`：列、主键、索引、唯一、FK、CHECK、注释、schema、`renamed_from`。

### 类型比较（`types.py`）

1. 用目标方言编译类型字符串（`type_.compile(dialect=...)`）。
2. 归一化：`INT4→INTEGER`、`INT8→BIGINT`、`CHARACTER VARYING→VARCHAR`、`DECIMAL→NUMERIC`、`BOOL→BOOLEAN`、`TIMESTAMPTZ→TIMESTAMP WITH TIME ZONE`、MySQL 整数显示宽度去掉、`TINYINT(1)→BOOLEAN` 等。
3. 解析 `TypeInfo(family, length, precision, scale, size, timezone, enum_name)`。
4. `compare_types(actual, desired)`：
   - 同 -> `equal`。
   - `VARCHAR(n)` 长度比较 -> `widen` / `narrow`；`string ↔ text` 同理。
   - 整数按位宽（8/16/24/32/64）比较（signed/unsigned 不同视为 `cast`）。
   - `NUMERIC(p,s)`：整数位与小数位都不减 -> widen；都不增 -> narrow；混合 -> cast；无精度视为放宽。
   - float / binary 按容量；`DATETIME` 时区变化 -> `cast`；`JSON ↔ JSONB` -> `cast`；enum 名称/值不同 -> `cast`；跨族 -> `cast`。

server default 只比较 `Column.server_default`（Python 侧 `default / default_factory / onupdate` 永远不进 DDL）。`normalise_default` 去掉 PG 顶层 `::type` 转换、外括号、简单数字/布尔引号、引号外小写，保留 `nextval(...)` 等函数调用；PG 自增主键的 `nextval(...)` 默认值在反射时忽略。

## 4. Desired 提取（`desired.py`）

- 遍历 `metadata.tables`，按 `include / exclude` 过滤表名。
- 列：`type.type_info`；`nullable`（主键强制 False）；`get_column_default_string` 取 server default；`comment`（SQLite 忽略）；PK 单整数列 `autoincrement="auto"` 视为自增；`identity`、`computed`、`renamed_from`、`cast_expr` 从 `Column.info["sync"]` 读取。
- 索引：遍历 `table.indexes` / `idx.expressions`；`Column` 直接取列名，其它表达式用 `replacement_traverse` 把绑定列替换为无表限定的 `ColumnClause` 后编译（保证 `CREATE INDEX ... (lower(name))` 而不是 `lower(t.name)`）；读取方言选项 `where / using / include`（忽略 SQLAlchemy 默认 `False` 占位值）。
- 唯一约束：`UniqueConstraint`（排除 `PrimaryKeyConstraint`）。
- 外键：`table.foreign_key_constraints`，逐 `fk.elements` 取本地/目标列（目标表未显式建模时回退解析 `target_fullname`），动作规范化；`ondelete=None` 与 `NO ACTION` 等价。
- CHECK：`CheckConstraint.sqltext` 用方言编译（尽量 `literal_binds`）。
- PG 枚举：列的 `sa.Enum` 且方言为 postgresql 时收集为 `EnumIR(name, values, schema)`；MySQL 枚举保持内联列类型。

SQLModel 行为说明（已在 SQLModel 0.0.49 / SQLAlchemy 2.0 验证）：

- `Field(unique=True)` -> 未命名 `UniqueConstraint`。
- `Field(unique=True, index=True)` -> `Index(..., unique=True)`。
- `Field(index=True)` -> `Index`，默认名 `ix_<table>_<col>`。
- `Relationship()` 不进入 `__table__`，完全不参与同步；`link_model` 指向的 `table=True` 类作为普通表被同步（由 `models=` 列表包含）。

## 5. 反射（`introspect.py`）

- `inspect(conn)` 获取 table names（`include/exclude/schema` 过滤）；历史表 `_sqlmodel_sync_log` 由 API 自动加入 exclude。
- 列：`get_columns`：类型归一化；主键列 nullable 强制 False；`default` 归一化；PG 自增 PK 的 `nextval(...)` 视为无默认值；`comment / identity / computed`；`identity` 或 `autoincrement is True` 或整数 PK 视为自增。
- 主键：`get_pk_constraint`。
- 唯一约束：`get_unique_constraints`，记录名称（可能为 DB 生成名）与列。
- 索引：`get_indexes`；过滤：
  - `duplicates_constraint` 非空（PG 约束背后索引）；
  - 名称等于主键/唯一约束名（MySQL 唯一约束索引、PG 主键索引）；
  - `sqlite_autoindex_*`。
- SQLite 表达式索引：SQLAlchemy 反射会跳过并告警；本库在抑制 `SAWarning` 后查询 `sqlite_master`，把缺失的索引作为 `opaque=True, raw_sql=<原始 SQL>` 加入，diff 按名称匹配，重建表时按 `raw_sql` 重放。
- 外键：`get_foreign_keys` + `options`（ondelete/onupdate/deferrable/initially/match）。
- CHECK：`get_check_constraints`。
- 表注释：`get_table_comment`（SQLite 不支持）。
- PG 枚举：`inspector.get_enums()`；缺失时回退从列类型收集。

## 6. Diff（`diff.py`）

纯函数：`diff_schema(desired, actual, dialect, policy) -> Plan`，不访问数据库。

### 6.1 阶段

1. **PG 枚举**：缺失 -> `CreateEnumOp`；新增值 -> `AddEnumValueOp`；删除值 -> `skipped[D]`；公共值顺序不同 -> notice（PG 不能重排）。
2. **表改名**：`desired.renamed_from` 且旧表存在/新表不存在 -> `RenameTableOp`（`rename_tables` 开关），把 actual 表 key 改为新名并更新自引用 FK；旧新同时存在 -> notice。
3. **列改名**：`column.renamed_from` 且旧列存在/新列不存在 -> `RenameColumnOp`（`allow_renames`）；构建 `column_renames` 映射并生成"改名后的实际表" `adjusted_tables`（列、索引元素、唯一、FK、自引用 FK 同步改名）；旧新同时存在 -> notice。
4. **新表**：按 FK 依赖拓扑排序（`_topo_order_new_tables`）；环内 FK 在 PG/MySQL 上不内联（`skip_foreign_keys`），建表后追加 `AddForeignKeyOp(table_is_new=True)`；SQLite 允许前向引用，环内 FK 内联。自引用 FK 始终内联。每个新表生成 `CreateTableOp` + 每个索引 `CreateIndexOp`；FK 目标表/列在 desired 或 actual 中找不到时从建表中剔除并 `skipped[ADD]`。
5. **多余表**：actual 有而 desired 无 -> `skipped[D]`"tables are never dropped automatically"。
6. **已有表**：`_diff_existing_table`（见下）。

### 6.2 已有表比较

维护三组已匹配集合：唯一约束、索引、FK、CHECK，按以下顺序匹配：

1. **主键**不同 -> `skipped[D]`。
2. **列**：
   - actual 无：`AddColumnOp`；SQLite 非恒定默认值且未开重建 -> `skipped[ADD]`；开重建 -> 纳入重建变更。
   - 两边都有：`_diff_column` 计算 `changes`（`type/nullable_tighten/nullable_relax/set_default/drop_default/comment`）、`type_kind`（widen/narrow/cast）与策略跳过项；生成只包含"允许变更"的 `effective` 列（保证 MySQL 完整 `MODIFY` 不会带入被跳过的属性）；SQLite 有变更时开重建 -> 纳入重建，否则 `skipped[X]`；非 SQLite -> `AlterColumnOp`。
   - actual 多出的列 -> `skipped[D]`。
3. **唯一约束**：按列签名匹配（忽略顺序/名称）；也识别"等价唯一索引"作为已满足；同名不同定义 + `replace_named_constraints` -> `ReplaceUniqueOp`；否则 `skipped[X]`；新增 -> `AddUniqueOp`（SQLite 需重建）。多余唯一约束：`allow_relax_constraints` -> `DropUniqueOp`（SQLite 需重建），否则 `skipped[D]`。
4. **索引**：跳过 MySQL 不支持的部分/INCLUDE 索引；唯一索引可被等价唯一约束满足；匹配顺序：同名 opaque -> 签名相同 -> 同名不同定义（`replace_named_indexes` -> `ReplaceIndexOp`，否则 `skipped[X]`）-> 新增 `CreateIndexOp`；多余索引只 `skipped[D]`（MySQL 外键自动索引识别为 notice）。
5. **外键**：先把 actual FK 的 `ref_table/ref_columns` 通过 `table_renames / column_renames` 映射；签名匹配（列、引用表列、ondelete/onupdate 等）；同名或同列不同属性 -> `ReplaceForeignKeyOp`（需显式命名 + `replace_named_constraints`，SQLite 需重建），否则 `skipped[X]`；新增前检查目标存在 -> `AddForeignKeyOp`；多余 FK 可按 `allow_relax_constraints` 放松。
6. **CHECK**：签名匹配；同名不同表达式同理替换/跳过；新增 `AddCheckOp`；多余 CHECK 可按 `allow_relax_constraints` 放松。
7. **表注释**：PG/MySQL 且 `modify_columns` -> `SetTableCommentOp`。
8. **SQLite 重建合并**：若该表累积了任何 `rebuild_changes` 且 `sqlite_rebuild_tables=True`，保留 `RenameColumnOp`，丢弃该表的 `AddColumn / AlterColumn / CreateIndex / ReplaceIndex / AddUnique / ...`，只生成一个 `RebuildTableOp(desired_table, actual_table, changes, drop_extra_constraints)`。未开启重建时对应的 `skipped` 已在上面记录。

### 时间字段与默认值

- 类型：`DateTime`/`TIMESTAMP`、带/不带时区、`DATE`、`TIME`、`INTERVAL` 由 `types.py` 归一化；时区变化归类为 `cast`（X 级）；MySQL `DATETIME` 与 SQLite 文本时间不保存时区。
- 默认值来源：只把 `Column.server_default` 当作 DDL 默认值；`default` / `default_factory` / `onupdate` 属于 Python/ORM 侧，不进入 diff/DDL。因此新增 `NOT NULL` 时间列到非空表时必须有 `server_default`，否则预检阻塞。
- 默认表达式归一化：MySQL `now()`/`NOW(6)`/`CURRENT_TIMESTAMP()`/`LOCALTIME` 与 `CURRENT_TIMESTAMP`/`CURRENT_TIMESTAMP(6)` 等价；PostgreSQL `now()` 与 `CURRENT_TIMESTAMP` 等价；MySQL `CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP` 作为完整表达式比较与生成（反射返回相同完整表达式，二次同步幂等）。`onupdate` 不生成 MySQL `ON UPDATE` 子句；MySQL 自动更新时间需写在 `server_default` 中，PG 需要触发器或应用层 `onupdate`。
- 默认值变更（SET/DROP DEFAULT）为 M 级自动修改；PG 类型变更时渲染器会先 `DROP DEFAULT`、`ALTER TYPE`、再恢复默认值。

## 7. 操作级别

| 级别 | 代码 | 含义 | 例子 |
|---|---|---|---|
| A | `ADD` | 纯新增，自动 | 建表、加可空列、加索引、加约束（预检通过） |
| M | `MODIFY` | 可证明无损的修改，自动 | default 变化、可空收紧/放松、类型放宽、注释、改名（显式声明） |
| X | `EXPLICIT` | 有损风险/歧义，需 policy 开启 | 类型收窄、跨族 cast、替换显式命名索引/约束、SQLite 重建、放松约束 |
| D | `DESTRUCTIVE` | 永不自动执行 | 删列/表/索引/约束、改主键、identity/生成列变化、枚举删值、预检失败的修改 |

策略开关在 `diff` 阶段决定操作是进入 `ops` 还是 `skipped`；`skipped` 明确记录级别、表、变更描述与原因，`sync_schema` 的 `apply` 不会因为 `skipped` 失败，`mode="check"` 返回的 `needs_attention` 会把它当作需要注意。

## 8. 预检（`precheck.py`）

`planner.finalize_plan` 为每个保留的操作调用 `build_prechecks(op, dialect, max_sample, policy)`，生成 `Precheck(description, sql, sample_sql)`；`sql` 返回单标量"违规行数"，>0 或执行异常（例如 cast 失败）即阻塞：

| 操作 | 预检 SQL 形态 |
|---|---|
| `AddColumnOp` 非空且无默认/无生成表达式 | `SELECT COUNT(*) FROM t`（非空表即阻塞） |
| `AlterColumnOp` 收紧非空 | `SELECT COUNT(*) FROM t WHERE c IS NULL` |
| 类型收窄（字符串） | `length(CAST(c AS TEXT)) > n`（MySQL 用 `CHAR_LENGTH`） |
| 类型收窄（整数） | `c < min OR c > max` |
| 任意 narrow/cast | cast 后往返：`candidate IS NULL OR CAST(candidate AS old_type) <> c`（候选为 `CAST(c AS new_type)` 或 `policy.casts` 的表达式） |
| `AddUnique / ReplaceUnique / CreateIndex(unique) / ReplaceIndex(unique)` | 按列（或表达式）分组 `HAVING COUNT(*) > 1`，含 NULL 行跳过（符合 PG/MySQL/SQLite 默认语义） |
| `AddForeignKey / ReplaceForeignKey` | 子表本地列全部非空且 `NOT EXISTS` 父表匹配行（MATCH SIMPLE 语义） |
| `AddCheck / ReplaceCheck` | `SELECT COUNT(*) FROM t WHERE (expr) IS FALSE`（三值逻辑下 NULL 通过） |
| `RebuildTableOp` | 综合：新增 NOT NULL 无默认列的行数、收紧非空的 NULL 检查、类型收窄/cast、新增唯一/FK/CHECK/唯一索引的检查 |
| 大表估算 | `RebuildTableOp`、带类型变化的 `AlterColumnOp`、MySQL 任意 `AlterColumnOp`：`COUNT(*) > max_rows_for_rewrite` 且 `allow_expensive=False` 时附加阻塞预检 |

`Table_is_new=True` 的操作不生成数据预检（同计划中新建的表在创建索引/延迟 FK 时为空）。

执行预检失败时会尝试执行 `sample_sql` 抓最多 3 行放入 `op.block_sample`，并写入 `result.warnings`。

## 9. 规划与排序（`planner.py`）

`finalize_plan` 先对每个操作调用 `dialect.render_op(op, policy)` 生成 SQL；`UnsupportedChangeError`（例如 MySQL 部分索引、SQLite 非重建 ALTER）会转成 `skipped` 而不是崩溃。然后按类别稳定排序：

```
0 CreateEnum
1 AddEnumValue
2 RenameTable
3 CreateTable（保留 diff 的拓扑序）
4 SetTableComment
5 RenameColumn
6 AddColumn
7 AlterColumn
8 RebuildTable
9 DropForeignKey / DropCheck / DropUnique
10 CreateIndex / ReplaceIndex
11 AddUnique / ReplaceUnique
12 AddForeignKey / ReplaceForeignKey
13 AddCheck / ReplaceCheck
14 ValidateConstraint
```

排序后为每个操作生成预检。依赖保证：

- 新表按 FK 拓扑序创建；环内 FK 延迟到所有表创建后的第 12 组。
- 新表索引排在所有新表创建之后（第 10 组）。
- 括号/约束依赖的列已在第 6/7/8 组就绪；DROP 约束/索引在新增加载之前。
- 改名先于使用新名称的所有操作。

## 10. DDL 渲染与方言

`BaseDialect` 实现 PG 风格通用 DDL（`CREATE TABLE`、`ALTER TABLE ... ADD COLUMN`、`ALTER COLUMN TYPE/SET DEFAULT/DROP DEFAULT/SET NOT NULL/DROP NOT NULL`、`COMMENT ON`、`CREATE INDEX`、`ADD/DROP CONSTRAINT`、`VALIDATE CONSTRAINT`、位置参数化的标识符/字面量转义）。

### PostgreSQL（`postgresql.py`，基本复用 Base）

- 单整数自增主键 -> `SERIAL/BIGSERIAL/SMALLSERIAL`；有 `Identity` 时输出 `GENERATED BY DEFAULT AS IDENTITY`。
- 建表后追加 `COMMENT ON TABLE/COLUMN`（因为 PG 注释是独立语句）。
- 类型变更：先 `DROP DEFAULT`（旧默认值存在时），`ALTER COLUMN ... TYPE new [USING expr]`，再 `SET DEFAULT` / 可空 / 注释，避免旧默认值无法转换导致失败。
- `AddForeignKey/AddCheck`：对已存在表默认加 `NOT VALID`（`pg_add_constraint_not_valid=True`）；`pg_validate_new_constraints=True` 追加 `VALIDATE CONSTRAINT`。
- 唯一约束升级路径（`pg_create_unique_constraint_concurrently=True`）：`CREATE UNIQUE INDEX CONCURRENTLY` + `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE USING INDEX ...`，标记 `nontransactional`。
- `CREATE INDEX CONCURRENTLY`：`pg_create_index_concurrently=True` 时插入 `CONCURRENTLY` 并标记 `nontransactional`。
- 生成的约束名：未命名时用 `make_identifier(prefix, table, parts, max_len)` 生成稳定且截断带 8 位哈希的名字（PG 63 / MySQL 64）。
- `AddEnumValueOp` 单独在事务/连接中提交。

### MySQL（`mysql.py`）

- `column_sql`：`TYPE [NOT NULL] [DEFAULT ...] [AUTO_INCREMENT] [COMMENT '...']`；`TIMESTAMP`/`DATETIME` 由方言类型编译决定。
- `AlterColumnOp`：单条 `ALTER TABLE t MODIFY COLUMN <完整 desired 列定义>`；因为 `MODIFY` 会重置未写出的属性，diff 传入的是只包含允许变化的 `effective` 列。
- 索引：`CREATE [UNIQUE] INDEX name [USING method] ON t (elements)`；`DROP INDEX name ON t`；不支持 `WHERE/include/CONCURRENTLY`。
- 约束：`DROP FOREIGN KEY` / `DROP CHECK` / `DROP INDEX`（唯一）；`ADD CONSTRAINT ...`；外键不输出 `DEFERRABLE/INITIALLY/MATCH`；表注释 `ALTER TABLE t COMMENT = '...'`，建表 `) COMMENT='...'`。
- `RENAME TABLE old TO new`。

### SQLite（`sqlite.py`）

- 单列主键内联 `... PRIMARY KEY`；`AUTOINCREMENT` 不强制输出（与 SQLAlchemy 默认一致，`INTEGER PRIMARY KEY` 即 rowid 别名）；不支持注释。
- 原生方法覆盖：加列、建/删索引、重命名表/列；`ALTER COLUMN` 与所有 `ADD/DROP CONSTRAINT` 抛 `UnsupportedChangeError`（除非走重建）。
- `rebuild_plan(op)`：
  1. 合并目标表：desired 列 + 库中多出的列（保留数据）；desired 约束 + 库中多出的约束（除非 `drop_extra_constraints=True`）；desired 索引 + 库中多出的索引（opaque 索引带 `raw_sql`）；主键在 desired 与 actual 不一致时保留 actual（主键变更永不自动）。
  2. `CREATE TABLE __sqlmodel_sync_new_<table> (...)`（外键引用原始表名，重命名后自洽）。
  3. `INSERT INTO new (cols) SELECT ... FROM old`：对显式 `cast_expr` 且类型变化的列用表达式，其余依赖 SQLite 类型亲和性转换。
  4. 事务内校验新旧行数一致、`DROP TABLE old`、`ALTER TABLE new RENAME TO old`、重放索引（opaque 用原始 SQL，其余按 desired 编译）。
  5. `PRAGMA foreign_key_check` 过滤被重建表的结果；失败回滚并恢复 `PRAGMA foreign_keys` 原状态。

## 11. Guard（`guard.py`）

`guard_statement(sql, op)` 规则：

- 永远禁止：`TRUNCATE`、`DELETE FROM`、`DROP COLUMN`、`DROP SCHEMA/TYPE/DATABASE`、MySQL `CHANGE COLUMN`。
- `DROP TABLE` 只允许 `RebuildTableOp` 且每条 SQL 恰好一个。
- `DROP DEFAULT / DROP NOT NULL` 只允许 `AlterColumnOp`。
- `DROP INDEX` 只允许 `ReplaceIndexOp / ReplaceUniqueOp / DropUniqueOp`。
- `DROP CONSTRAINT` 只允许替换/放松唯一/FK/CHECK 的操作；`DROP FOREIGN KEY` 只允许替换/放松 FK；`DROP CHECK` 只允许替换/放松 CHECK。
- `MODIFY COLUMN` 只允许 `AlterColumnOp`；`RENAME TABLE/COLUMN` 只允许对应改名操作或重建内部重命名。
- 违规抛 `DDLGuardError`（内部错误，不捕获为普通 blocked）。

`guard_plan(plan)` 在 `finalize_plan` 之后、执行之前运行。

## 12. 执行器（`executor.py`）

流程：

1. 记录开始时间；构造 `SyncResult`；PG 先 `rollback()` 清理反射/加锁产生的只读事务。
2. `_apply_session_timeouts()`：PG `SET lock_timeout` / `SET statement_timeout`（然后 commit 使其持久化）；MySQL `SET SESSION lock_wait_timeout`；SQLite `PRAGMA busy_timeout`；失败仅 debug 日志。
3. 对所有 pending 操作执行预检（只读），标记 `blocked`；PG 再 rollback 清理预检事务。
4. `mode in ("plan", "check")` 或 `dry_run`：直接返回（blocked 已标注，不执行）。
5. `on_blocked="raise"` 且存在 blocked：抛 `SyncBlockedError`（不执行任何操作）。
6. 执行 pending：
   - **PostgreSQL**：`tx = conn.begin()`；遇到 `op.nontransactional` 或 `AddEnumValueOp`：先 `tx.commit()`，用 Engine 的 autocommit 连接执行（`AddEnumValueOp` 在仅传 Connection 时用独立事务执行并提交），再开新事务；普通操作在当前事务内执行。异常时回滚当前事务并把本事务内已标记 applied/already_exists 的操作状态恢复为 pending，再抛 `SyncExecutionError`（携带部分结果）。
   - **MySQL / SQLite**：连接为 AUTOCOMMIT，顺序执行；`RebuildTableOp` 走 `_execute_sqlite_rebuild`（PRAGMA foreign_keys 关闭 → `BEGIN IMMEDIATE` → 建新表/拷贝/行数校验/DROP/RENAME/索引/FK check/COMMIT → 恢复 PRAGMA）。
7. `_execute_op_on(conn, op)`：逐条 `exec_driver_sql(stmt)`；若异常被 `_is_already_exists` 判定为重复对象（PG SQLSTATE 42P07/42701/42710/42P06、MySQL errno 1050/1060/1061/1022/1826/1827/1007、SQLite/通用消息 `duplicate column/table/index/...`、`already exists`），标记 `already_exists` 并跳过该操作余下语句；其它异常抛 `SyncExecutionError`。
8. 汇总 `applied / already_exists / blocked`；更新 `duration_ms`。

`SyncResult` 属性：`ok`（无 failed）、`pending`、`needs_attention`（pending/blocked/skipped 非空，供 check/CI）、`changed`（有 applied 或 already_exists，用于决定是否写历史）、`summary()`、`explain()`、`to_sql()`、`raise_for_blocked()`。

`api.sync_schema` 负责：接收 `Engine` / `Connection`；`include/exclude/schema`；自动把 `policy.history_table` 加入反射排除；获取 `MigrationLock`；反射 → diff → finalize → guard → Executor；`record_history`；`verify_after_apply` 重新反射并 diff 生成 `verification_plan` 与 warning。

## 13. 锁、超时与历史

### 锁（`locking.py`）

- 锁 key：`url_without_password|schema` 的 SHA；PG 取 SHA256 前 8 字节拆成两个 int32 使用 `pg_try_advisory_lock(k1, k2)`；MySQL `GET_LOCK('sqlmodel_sync:<sha1[:32]>', wait)`；SQLite 在数据库文件旁创建 `<db>.sqlmodel_sync.lock` 文件，Windows 用 `msvcrt.locking(LK_NBLCK)` / POSIX 用 `fcntl.flock`，`:memory:` 使用按 key 分组的 `threading.Lock`。
- `lock_timeout` 内轮询 `retry_interval=0.2s`；拿不到锁：`on_lock_unavailable="skip"` 时返回 `lock_acquired=False` 与 warning；`"raise"` 时抛 `SyncLockError`。
- 释放：PG `pg_advisory_unlock` + commit；MySQL `RELEASE_LOCK`；文件锁 unlock+close；线程锁 release。PG advisory lock 是会话级，rollback 不会释放，因此整个同步期间持锁。

### 审计表（`history.py`）

- 表结构（方言特化 id/时间类型）：`id, applied_at, plan_hash, desired_hash, actual_hash, dialect, app_version, duration_ms, applied_ops(JSON 文本), skipped_ops(JSON 文本)`。
- `CREATE TABLE IF NOT EXISTS` + 参数化 INSERT；MySQL `applied_at` 用不带时区的 UTC 字符串（避免 DATETIME 严格模式拒绝 ISO `+00:00`）。
- 仅当 `result.changed` 且 `record_history=True` 时写入；失败只 warning，不影响发布。
- 同步时反射排除历史表，所以历史表自身不会出现在 `skipped` 里。

## 14. 推荐发布工作流

1. **开发阶段**：CI 运行 `sync_schema(..., mode="check")`，检查 `result.needs_attention`（或 `blocked` / `pending`），有新增/修改/被阻塞/多余对象时由脚本决定非零退出，提醒评审。
2. **上线阶段**：
   - 新增列/索引/约束：直接发布，自动以 A 级执行。
   - 安全字段修改（default、可空性、放宽类型）：自动以 M 级执行，预检不过就 `BLOCKED` 不影响发布。
   - 收窄/跨族转换：发布命令显式加 `--allow-narrow/--allow-cast`（或 Policy），预检证明无数据受损才执行。
3. **改名/拆列**：模型加新列（或声明 `renamed_from`）→ 发布自动加列/改名 → 双写/回填 → 切读 → 旧列保留并持续被报告；需要物理删除时由 DBA 人工执行清理 SQL，不经过自动发布。
4. **收敛验证**：开启 `verify_after_apply=True`，或发布后执行 `mode="check"` 确认 `needs_attention=False`（允许存在 D 级历史遗留对象时，检查 `blocked/pending` 为空即可）。

## 15. 测试与扩展

- 手动真实建表示例：`examples/manual_create_tables.py`（PostgreSQL 独立 schema / MySQL 独立 database / SQLite 本地文件；表保留供检查并打印清理 SQL）。
- 全字段类型/属性手动模型：`examples/full_types_models.py` + `examples/full_types_manual_test.py`（仅 PostgreSQL/MySQL；覆盖整数/数值/浮点/布尔/字符串/文本/JSON/二进制/UUID/枚举/日期时间、主键/唯一/索引/CHECK/外键/关系、默认值/注释/可空等；已验证真实 PG 与 MySQL 首次建表及二次幂等）。
- 修改已有表字段属性手动测试：`examples/full_types_models_v2.py` + `examples/full_types_alter_test.py`（对 v1 真实表执行长度放宽、数值精度放宽、注释增改、默认值变更、可空放松、新增带注释列、表注释变更；真实 PG 与 MySQL 均 `applied=31, blocked=0, skipped=0`，二次同步零操作，逐项反射校验 0 问题，已有行值/行数不变，新行使用新默认值，最终 plan 收敛）。

- 本地/单元测试 72 个：`tests/test_types.py`、`test_diff.py`、`test_ddl_postgresql.py`、`test_ddl_mysql.py`、`test_integration_sqlite.py`。
- 真实数据库测试 52 个：`tests/test_live_dialects.py`，由环境变量 `SQLMODEL_SYNC_TEST_PG_DSN` / `SQLMODEL_SYNC_TEST_MYSQL_DSN` 开启；每个用例创建隔离的 PostgreSQL schema / MySQL database 并在结束后删除（不会触碰现有表）。
- 本地测试用 SQLAlchemy 方言实例验证 PG/MySQL SQL 编译与策略；SQLite 使用真实文件数据库做完整端到端（含事务重建、锁、历史、异步）。开启两只真实数据库后完整套件为 119 passed / 5 skipped（按方言跳过不适用的 PG-only / MySQL-only 用例）。
- 异步测试：本地 SQLite+aiosqlite（`async_sync_schema` 的建表、幂等、事务重建、阻塞）；真实 PostgreSQL+psycopg async / asyncpg（建表/字段修改/阻塞/幂等、`CONCURRENTLY` 并发索引与并发唯一约束、`verify_after_apply`）；真实 MySQL+aiomysql / asyncmy（建表/字段修改/阻塞/幂等、审计历史持久化）。
- 异步路径实现要点：`async_sync_schema` 在 `AsyncConnection` 上通过 `run_sync` 复用同一套同步核心；对 SQLite/MySQL 先 `rollback()` 再切换到 `AUTOCOMMIT`（`AsyncConnection` 可能已有隐式事务，直接改 isolation_level 会报错）；PG 并发 DDL 仍通过 `sync_engine` 的 autocommit 连接执行并已验证可用。
- 异步驱动无关性：库运行时不 import 任何数据库驱动，只依赖 `AsyncEngine`/`AsyncConnection` 通用 API 与 `dialect.name`；live 测试额外覆盖 psycopg async / asyncpg / aiomysql / asyncmy 四种异步驱动。asyncpg 暴露并修复了 history 写入 `TIMESTAMPTZ` 必须传 `datetime` 对象（而非 ISO 字符串）的问题。
- 手动 v2 修改测试暴露并修复：PostgreSQL `ADD COLUMN ... COMMENT` 之前只生成 ALTER 语句、未追加 `COMMENT ON COLUMN`（MySQL 已在列定义中内联 COMMENT），现在 PG 的 `AddColumnOp` 对带注释列会追加第二条 `COMMENT ON COLUMN` 语句，并补了 DDL 单测与真实 PG/MySQL live 用例。
- 新建表外键顺序修复：MySQL 新表全部外键延迟为 `AddForeignKeyOp`；PostgreSQL 对循环 FK、引用独立唯一索引/当前缺索引目标的新表 FK 延迟为 `AddForeignKeyOp`，引用内联 PK/UNIQUE 约束的保持内联。Planner 顺序保证 `CreateTable → CreateIndex → AddUnique → AddForeignKey`，解决 MySQL 6125 与半迁移重试问题；新增 MySQL/PostgreSQL DDL 单测和真实 PG/MySQL 的 fresh + half-migrated 测试。
- 系统审计中发现的其它方言问题（均已有回归测试/真实库验证）：
  - PostgreSQL：`FLOAT`/`DOUBLE PRECISION`/`REAL`/`FLOAT(24)`/`FLOAT(53)` 的位宽归一化（不改变 DDL 原始拼写，但 DDL 中的 `DOUBLE` 输出为 `DOUBLE PRECISION`）；`TIMESTAMP(3) WITH TIME ZONE` 等非 6 位精度不再被误判为默认 timestamp；索引 `DESC`（`column_sorting`）、表达式索引（`lower(name::text)`→`lower(name)`）、部分索引 `WHERE`、`INCLUDE`/`USING` 全部幂等；`ADD COLUMN` 带注释会追加 `COMMENT ON COLUMN`。
  - MySQL：按类型归一化布尔 (`'1'`/`'0'`↔`true`/`false`)、整数/数值 (`'0'`/`'0.00'`)、浮点、`YEAR`、`BIT` 默认值；修复 BIT 默认值反射丢失（回查 `information_schema`）；`VARCHAR DEFAULT '123'` 保留引号；表达式默认值自动加 `(...)`；`SET` 字面量大小写保留；无符号整数/数值类型正确归类（有符号↔无符号为 `cast`）；MySQL/SQLite 索引方向按约定忽略并且同名/同签名索引匹配不再重复消费实际索引。
  - 默认值归一化拆成基础 `normalise_default()` + 类型感知 `normalise_typed_default()`；`normalise_default()` 不再无条件剥离数字/布尔字面量引号，避免把 VARCHAR 默认值 `'123'` 渲染成裸 `123`。
- 手动全类型模型测试暴露并修复：PostgreSQL 反射 `Float` 为 `DOUBLE PRECISION`，模型期望为 `FLOAT`，原比较返回 `cast` 导致二次同步误报；现在 float 类型按存储位宽（32/64）比较，`Float()`/`DOUBLE PRECISION` 等价，`Float(24)`/`REAL` 等价，且不改变 DDL 中原始类型拼写。
- 真实 MySQL 测试暴露并修复的反射细节：字符类型编译带 `COLLATE ...` 后缀需在类型归一化时剥离；CHECK 反射给每个比较项加括号、字符串字面量前加 `_utf8mb4` 字符集前缀（如 `_utf8mb4'admin'`），`canonical_expr` 需要去掉简单谓词括号、字符集前缀并归一化逗号/括号空白；PostgreSQL 会把 `IN (...)` 反射成 `::text = ANY (ARRAY[...]::text[])`，也归一化回 `IN (...)`；MySQL `CAST` 目标类型需映射（`SIGNED`/`CHAR`/`BINARY`）且往返校验使用二进制比较避免 collation 混用。
- 扩展新方言：继承 `BaseDialect`，覆盖 `column_sql / alter_column_statements / create_index_sql / drop_*_sql / rename_table_sql / validate_constraint_sql`，在 `dialect.get_dialect` 注册；`introspect` 如需补充 catalog 查询在 `_table_ir` 内做方言分支。
- 扩展操作：在 `ops.py` 增加操作类 -> `diff.py` 生成 -> `BaseDialect.render_op` 渲染 -> `guard.py` 允许对应关键字 -> `precheck.py` 增加预检 -> `planner._ORDER` 指定排序组。

## 16. 已知限制与后续可做

- 真实 PostgreSQL / MySQL 测试已可运行（`tests/test_live_dialects.py`，由环境变量开启）；默认 CI 未配置容器化服务，建议将这两个 DSN 作为 CI secret 或接入 testcontainers。
- 未自动注入 MySQL 8 `ALGORITHM=INSTANT/INPLACE, LOCK=NONE` 与 gh-ost/pt-osc 集成；大表变更依赖行数阈值与 `allow_expensive` 保护。
- 非默认 schema 的 ALTER/INDEX/CONSTRAINT 语句按 `search_path` 解析；多 schema 需要连接 `search_path` 或按 schema 运行。
- CHECK 表达式只做规范化文本比较；复杂表达式（函数、子查询、方言特有语法）可能被报告为变化，需要显式命名后替换或人工处理。
- SQLite/MySQL 索引的排序方向与部分复杂表达式反射不完整；opaque 索引只按名称匹配。
- 独立序列、触发器、视图、RLS、分区、权限、数据回填、主键/identity 变更不在范围内（设计上永不自动处理）。
