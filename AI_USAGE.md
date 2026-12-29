# AI 使用指南与提示词（sqlmodel-sync）

这份文档给两类读者：

- **想直接让 AI 帮自己接入/使用本库的用户**：复制下面的“提示词”给 AI 即可。
- **需要维护本库的开发者 / AI Agent**：查看后面的 API 速查、调用模板和约定。

> 核心定位：`sqlmodel-sync` 是 SQLModel / SQLAlchemy 的**只增、无损**数据库表结构同步库。
> 不提供 CLI、不接受 DSN 字符串、不捆绑任何数据库驱动；只复用应用已有的 `Engine` / `Connection` / `AsyncEngine`。
> 运行时依赖只有 `sqlalchemy>=2.0` 和 `sqlmodel>=0.0.16`。

---

## 1. 复制即用提示词（中文）

把下面整段发给 AI 编程助手（Cursor / Claude Code / Codex / Copilot 等），并附上你的模型文件路径或粘贴模型代码：

```text
你正在一个使用 SQLModel 的 Python 项目中工作。数据库表结构同步统一使用 `sqlmodel-sync` 库完成。
禁止使用 Alembic、禁止调用 SQLModel.metadata.create_all() 做发布同步、禁止手写 DDL / 迁移版本文件。

【库的定位与约束】
- sqlmodel-sync 是只增、无损的 schema 同步库：不删除任何列、表、索引、约束；会删除/改值/改主键的操作只会报告，不会自动执行。
- 库不提供 CLI、不接受 DSN 字符串、不内置数据库驱动。必须复用项目已有的 SQLAlchemy Engine / Connection / AsyncEngine（同一个连接池和驱动）。
- 运行时只需要 sqlalchemy 和 sqlmodel；不要为了本库要求安装驱动。

【API】
from sqlmodel_sync import sync_schema, async_sync_schema, Policy
- 同步：
  result = sync_schema(engine, SQLModel.metadata)
  result = sync_schema(engine, models=[User, Order, OrderItem])
- 异步（参数/返回值相同）：
  result = await async_sync_schema(async_engine, SQLModel.metadata)
- engine 必须是项目已有的 Engine 或 Connection；async_engine 必须是已有的 AsyncEngine。
- metadata 默认 SQLModel.metadata；传 models=[...] 时只同步这些 table=True 的模型（被外键引用或作为 link_model 的模型需要一起传入）。
- 可选参数：include=、exclude=、schema=、mode="apply"|"plan"|"check"、policy=Policy(...)、dry_run=True、on_blocked="skip"|"raise"、app_version=、log=。

【调用位置】
- 在应用启动生命周期内调用（如 FastAPI lifespan）。sync_schema 是同步阻塞函数：在 async lifespan 中可以直接调用（不要 await），启动期耗时短时可接受；更推荐 `await asyncio.to_thread(sync_schema, ...)` 避免阻塞事件循环；如果已有 AsyncEngine，优先 `await async_sync_schema(async_engine, ...)`。
- 多 worker 同时调用是安全的：库用数据库 advisory lock 串行化，重复调用幂等。
- 不要把同步放在 import 顶层。

【修改 SQLModel 模型时的规则】
1. 只改 SQLModel 模型（table=True），由 sync_schema 自动生成并执行 SQL；不要新建迁移文件。
2. 给已有非空表新增 NOT NULL 列：必须提供 server_default（如 server_default=func.now() 或 text("'x'")）。Python 的 default / default_factory / onupdate 不会生成数据库 DEFAULT，会被预检标记 blocked。
3. 新增可空列、带 server_default 的 NOT NULL 列会自动执行。非空表加无默认的非空列会被 blocked，不要猜默认值。
4. 类型放宽默认允许；收窄需要 Policy(allow_narrow=True)；跨类型族转换需要 Policy(allow_cast=True)（可用 Policy(casts={"table.column": "SQL表达式"})）。所有修改前都会做只读预检，数据不满足时 blocked，不会丢数据。不要未经用户确认擅自打开 allow_narrow / allow_cast / allow_expensive / replace_named_* / allow_relax_constraints。
5. 默认值、可空性、注释变更会自动执行并预检。删除列/表/索引/约束永不允许自动执行，只出现在 result.skipped（D 级）中；不要试图让库删除对象。
6. 改名必须显式声明：
   - 列改名：Column("new_name", ..., info={"sync": {"renamed_from": "old_name"}})
   - 表改名：在模型类定义后设置 Model.__table__.info["sync"] = {"renamed_from": "old_table"}
   未声明的改名会被当作“新增新列 + 保留旧列”。
7. 关系与多对多：Relationship() 本身不产生 DDL，不用管；多对多 link_model 必须是 table=True 的 SQLModel 类，并传给 models=[...]；Field(unique=True) 是唯一约束，Field(unique=True, index=True) 是唯一索引，库会自动识别。
8. 时间字段：Python default_factory / onupdate 不进入 DDL；created_at 用 server_default=func.now()。MySQL 数据库级自动更新 updated_at 用 server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")；PostgreSQL 没有列级 ON UPDATE，需要触发器或 ORM onupdate。时区/精度变化属于类型变化，需要时显式允许。
9. 变更较大时先用 mode="plan" 查看 result.explain() / result.to_sql() 与 blocked 原因；CI 中用 mode="check"，检查 result.needs_attention。
10. 结果处理：result.summary() 记日志；检查 result.blocked、result.skipped、result.notices、result.warnings；默认 blocked 会被跳过不抛异常，需要严格失败时使用 on_blocked="raise" 或 result.raise_for_blocked()。数据库执行错误会抛 SQLModelSyncError 子类，不要吞掉。

【禁止事项】
- 不要用 metadata.create_all() 做发布同步，不要引入 Alembic 或手写 ALTER SQL。
- 不要传 DSN 字符串给 sync_schema，不要在库外重新创建第二个 Engine/驱动；复用项目现有 engine。
- 不要删除 result.skipped 对应的旧列/旧表/索引/约束。
- 不要擅自通过 allow_narrow/allow_cast/allow_relax_constraints 等策略绕过 blocked。
- 不要用触发器、视图、存储过程等做本库的替代方案（库不管理它们）。

【典型代码】
# 同步项目（FastAPI lifespan 示例）
from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI
from sqlmodel import SQLModel
from sqlmodel_sync import sync_schema

@asynccontextmanager
async def lifespan(app: FastAPI):
    result = await asyncio.to_thread(sync_schema, engine, SQLModel.metadata)
    logger.info(result.summary())
    for op in result.blocked:
        logger.warning("blocked: %s -> %s", op.describe(), op.block_reason)
    yield

# 异步应用
from sqlmodel_sync import async_sync_schema
result = await async_sync_schema(async_engine, SQLModel.metadata)

完成后请说明：修改了哪些模型、sync_schema 接入位置、期望的 applied/blocked/skipped、以及需要人工处理的 D 级遗留对象。
```

---

## 2. 复制即用提示词（English，给英文 AI 工具）

```text
You are working in a Python project that uses SQLModel. Use the `sqlmodel-sync` library for database schema synchronisation.
Do NOT use Alembic, do NOT use SQLModel.metadata.create_all() for deployments, and do NOT write raw DDL / migration files.

Core rules:
- sqlmodel-sync is additive and lossless: it never drops columns, tables, indexes or constraints. Destructive changes are only reported in `result.skipped` (level D).
- The library has no CLI, accepts no DSN string, and bundles no DB driver. Pass the application's existing SQLAlchemy Engine / Connection / AsyncEngine (same driver and pool). Runtime deps are only sqlalchemy>=2.0 and sqlmodel>=0.0.16.
- API:
  from sqlmodel_sync import sync_schema, async_sync_schema, Policy
  result = sync_schema(engine, SQLModel.metadata)
  result = sync_schema(engine, models=[User, Order, OrderItem])
  result = await async_sync_schema(async_engine, SQLModel.metadata)
  Optional args: include=, exclude=, schema=, mode="apply"|"plan"|"check", policy=Policy(...), dry_run=True, on_blocked="skip"|"raise", app_version=, log=.
- Call it during application startup (FastAPI lifespan). sync_schema is blocking: in an async lifespan you may call it directly (without await) for short startup work, or use `await asyncio.to_thread(sync_schema, ...)` to avoid blocking the event loop; if the app already uses an AsyncEngine, prefer `await async_sync_schema(async_engine, ...)`. Never call at import time. Multiple workers are safe (advisory lock + idempotent converge).
- Adding a NOT NULL column to a non-empty table requires `server_default=` (e.g. func.now() or text("'x'")); Python `default`/`default_factory`/`onupdate` are not DDL and will cause the operation to be blocked. Do not invent defaults.
- Type widening is automatic. Narrowing requires Policy(allow_narrow=True); cross-family conversion requires Policy(allow_cast=True) (optionally casts={"table.column": "expr"}). All modifications run read-only prechecks and are blocked if existing data would be lost. Never enable allow_narrow/allow_cast/allow_expensive/replace_named_*/allow_relax_constraints without explicit user approval.
- Defaults, nullability and comments are safe modifications. Dropping columns/tables/indexes/constraints is never automatic; they appear in result.skipped.
- Renames must be explicit: Column("new", ..., info={"sync": {"renamed_from": "old"}}); table rename via Model.__table__.info["sync"] = {"renamed_from": "old_table"} after class definition.
- Relationship() produces no DDL. Many-to-many link_model must be a table=True SQLModel class and be included in models=[...]. Field(unique=True) is a unique constraint; Field(unique=True, index=True) is a unique index.
- Time fields: server_default=func.now() for created_at; Python default_factory/onupdate are not DDL. MySQL DB-level auto-update: server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"); PostgreSQL has no column-level ON UPDATE (use a trigger or ORM onupdate). Timezone/precision changes are type changes requiring explicit policy.
- Use mode="plan" first for risky changes; CI uses mode="check" and checks result.needs_attention. Log result.summary(); inspect result.blocked/skipped/notices/warnings. Default blocked ops are skipped without raising; use on_blocked="raise" or result.raise_for_blocked() for strict mode. Do not swallow execution exceptions (SQLModelSyncError subclasses).
- Never use metadata.create_all() for deployment, never pass a DSN string, never create a second engine inside the library call, never delete objects listed in result.skipped.
```

---

## 3. API 速查

```python
from sqlmodel_sync import sync_schema, async_sync_schema, Policy, SyncResult

# 同步：Engine 或 Connection
result = sync_schema(
    engine,
    metadata=None,          # 默认 SQLModel.metadata；也可传任意 SQLAlchemy MetaData
    *,
    models=None,            # [User, Order, ...]：table=True 的 SQLModel 类列表
    include=None,           # 只同步这些表名（str 或可迭代）
    exclude=(),             # 排除这些表名
    schema=None,            # 数据库 schema（多 schema 见 README 限制）
    mode="apply",           # "apply" | "plan" | "check"
    policy=None,            # Policy(...) 控制可选修改
    dry_run=False,          # True 等价于 mode="plan"
    on_blocked=None,        # "skip"（默认）| "raise"
    app_version=None,       # 写入审计表
    log=None,               # logging.Logger
) -> SyncResult

# 异步：只接收 AsyncEngine（内部 run_sync 复用同步核心）
result = await async_sync_schema(
    async_engine, metadata=None, *, models=None, include=None, exclude=(),
    schema=None, mode="apply", policy=None, dry_run=False,
    on_blocked=None, app_version=None, log=None,
) -> SyncResult
```

### SyncResult

| 成员 | 说明 |
|---|---|
| `result.applied` | 本次真实执行成功的 `Op` 列表 |
| `result.already_exists` | 并发/重跑下已存在的对象（算成功） |
| `result.blocked` | 预检未通过被跳过的 `Op`（含 `block_reason` / `block_sample`） |
| `result.skipped` | 策略未开启或 D 级不可执行的 `SkippedChange`（额外列/表/索引/约束、主键变化等） |
| `result.notices` | 非阻塞提示（如 MySQL 外键自动索引、枚举顺序等） |
| `result.warnings` | 运行期 warning 文本 |
| `result.ok` | 无 failed 操作 |
| `result.pending` | 尚未执行（plan/check 模式）的操作 |
| `result.needs_attention` | 有 pending / blocked / skipped，适合 CI 判断 |
| `result.changed` | 有 applied 或 already_exists（决定是否写历史） |
| `result.explain()` | 人读计划 + SQL |
| `result.to_sql()` | 所有生成 SQL 文本 |
| `result.summary()` | 一行摘要 |
| `result.raise_for_blocked()` | 存在 blocked 时抛 `SyncBlockedError` |
| `result.verification_plan` | `verify_after_apply=True` 时二次校验计划 |
| `result.history_recorded` | 是否写入 `_sqlmodel_sync_log` |

### Policy 关键开关（默认值）

| 开关 | 默认 | 说明 |
|---|---|---|
| `modify_columns` | `True` | 是否允许列修改 |
| `allow_widen` | `True` | 类型放宽自动允许 |
| `allow_narrow` | `False` | 类型收窄需显式开启（仍要预检通过） |
| `allow_cast` | `False` | 跨类型族转换需显式开启 |
| `casts` | `{}` | `{"table.column": "USING 表达式"}` |
| `allow_renames` / `rename_tables` | `True` | 显式 `renamed_from` 声明后允许改名 |
| `replace_named_indexes` | `False` | 同名不同定义索引替换 |
| `replace_named_constraints` | `False` | 同名不同定义约束替换 |
| `allow_relax_constraints` | `False` | 允许删除模型外的命名约束（放松） |
| `sqlite_rebuild_tables` | `False` | SQLite 事务内重建表以完成 ALTER/约束修改 |
| `pg_create_index_concurrently` | `False` | PG `CREATE INDEX CONCURRENTLY`（需传 Engine） |
| `pg_create_unique_constraint_concurrently` | `False` | PG 并发唯一约束 |
| `pg_add_constraint_not_valid` | `True` | PG 已有表新增 FK/CHECK 使用 `NOT VALID` |
| `pg_validate_new_constraints` | `False` | 同一事务内继续 `VALIDATE CONSTRAINT` |
| `max_rows_for_rewrite` / `allow_expensive` | `500_000` / `False` | 大表重写保护 |
| `lock_timeout` | `5.0` | 迁移互斥锁等待秒数 |
| `db_lock_timeout` | `5.0` | DDL 锁等待超时秒数（PG `lock_timeout` 等） |
| `statement_timeout` | `None` | PG `statement_timeout` 秒数 |
| `on_blocked` | `"skip"` | `"raise"` 则存在 blocked 时直接抛错不执行 |
| `on_lock_unavailable` | `"skip"` | 拿不到锁时跳过；`"raise"` 抛 `SyncLockError` |
| `record_history` | `True` | 写 `_sqlmodel_sync_log` 审计表 |
| `verify_after_apply` | `False` | 执行后重新反射校验 |

## 4. 常见用法模板

### FastAPI 同步 Engine

```python
from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI
from sqlmodel import SQLModel
from sqlmodel_sync import sync_schema

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 方式 A（推荐，避免阻塞事件循环）：同步 Engine 放到线程池
    result = await asyncio.to_thread(sync_schema, engine, SQLModel.metadata)
    # 方式 B（启动期耗时短也可）：直接同步调用，不要 await，会阻塞事件循环
    # result = sync_schema(engine, SQLModel.metadata)
    # 方式 C（应用已有 AsyncEngine 时）：result = await async_sync_schema(async_engine, SQLModel.metadata)
    logger.info(result.summary())
    yield

app = FastAPI(lifespan=lifespan)
```

### 只同步显式模型（推荐）

```python
result = sync_schema(engine, models=[User, Order, OrderItem])
```

多对多 `link_model` 也必须是 `table=True` 的 SQLModel 类，并一起传入；被外键引用的模型不要漏传。

### 异步应用

```python
from sqlmodel_sync import async_sync_schema

result = await async_sync_schema(async_engine, SQLModel.metadata)
```

复用创建 `AsyncSession` 的同一个 `AsyncEngine`；库不创建 Engine、不读 DSN。支持的异步驱动已在测试中覆盖：psycopg async / asyncpg / aiomysql / asyncmy / aiosqlite。

### 先看计划再执行 / CI 检查

```python
plan = sync_schema(engine, SQLModel.metadata, mode="plan")
print(plan.summary())
print(plan.explain())
print(plan.to_sql())

# CI
check = sync_schema(engine, SQLModel.metadata, mode="check")
if check.needs_attention:
    raise SystemExit(1)
```

### 新增字段（已有表）

```python
# 可空列：直接执行
class User(SQLModel, table=True):
    phone: str | None = Field(default=None, max_length=20)

# 非空列：必须给 server_default，否则非空表会被 blocked
from sqlalchemy import Column, String, func, text

class User(SQLModel, table=True):
    note: str = Field(
        sa_column=Column(String(20), nullable=False, server_default=text("'pending'"))
    )
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
```

### 字段改名（显式声明）

```python
from sqlalchemy import Column, String

class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    mobile: str = Field(
        sa_column=Column("mobile", String(32), info={"sync": {"renamed_from": "phone"}})
    )

# 表改名（SQLModel 类定义之后设置）
User.__table__.info["sync"] = {"renamed_from": "old_users"}
```

### 类型收窄 / 跨族转换（需预检）

```python
policy = Policy(allow_narrow=True)
result = sync_schema(engine, SQLModel.metadata, policy=policy)
for op in result.blocked:
    print(op.describe(), op.block_reason, op.block_sample)

policy = Policy(allow_cast=True, casts={"user.age_text": "age_text::integer"})
result = sync_schema(engine, SQLModel.metadata, policy=policy)
```

有超长/越界/不可逆转换的数据时对应操作会 blocked，不会截断或改值；修正数据后重跑即可。

### 替换同名索引 / 约束（显式命名）

```python
policy = Policy(replace_named_indexes=True, replace_named_constraints=True)
result = sync_schema(engine, SQLModel.metadata, policy=policy)
```

### 放松模型外约束（危险，显式开启）

```python
policy = Policy(allow_relax_constraints=True)
```

### SQLite 重建表（字段修改/约束修改）

```python
policy = Policy(sqlite_rebuild_tables=True)
result = sync_schema(engine, SQLModel.metadata, policy=policy)
```

### 时间字段（created_at / updated_at）

```python
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, func, text

class Item(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
    )

# MySQL 数据库级自动刷新（PG 没有列级 ON UPDATE）
class MyItem(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(DateTime, nullable=False,
                         server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")),
    )
```

### PostgreSQL 并发索引 / 并发唯一约束

```python
policy = Policy(
    pg_create_index_concurrently=True,
    pg_create_unique_constraint_concurrently=True,
)
# 必须传 Engine（或 AsyncEngine），不能只传已有 Connection
result = sync_schema(engine, SQLModel.metadata, policy=policy)
```

## 5. 被 blocked / skipped 时怎么读

- `result.blocked`：数据不满足无损修改条件（NULL、重复、孤儿行、长度/范围/精度、往返 cast 失败、大表阈值等）。`op.block_reason` 是原因，`op.block_sample` 是最多 3 行样本。修正数据或调整模型后重跑即可。
- `result.skipped`：策略未开启（X 级）或永不自动的 D 级变化（模型删列/删表/删索引/删约束/改主键）。D 级旧对象需要人工清理，库不会动。
- `result.notices`：非阻塞提示（MySQL 外键自动索引、枚举值顺序等）。
- 需要 CI 严格失败时用 `mode="check"` + `result.needs_attention`，或 `on_blocked="raise"`。

## 6. 明确不做的事

- 不删列、不删表、不删索引/约束（除显式 `allow_relax_constraints=True` 放松命名约束）；不自动改主键、identity、生成列表达式。
- 不猜测改名（必须 `renamed_from` 声明）。
- 不做数据回填 DML（新增 NOT NULL 列请给 `server_default` 或人工回填后再收紧）。
- 不管理触发器、视图、存储过程、RLS、GRANT/角色、分区、独立序列、表空间/存储引擎选项。
- 不提供 CLI、不接受 DSN、不创建 Engine/驱动；数据库驱动（psycopg / asyncpg / pymysql / aiomysql / asyncmy / aiosqlite 等）由应用自行选择并安装。
- MySQL 不自动注入 `ALGORITHM=INSTANT/INPLACE` 在线 DDL 选项；大表操作依赖行数阈值与 `allow_expensive` 保护；PostgreSQL 多 schema 的 ALTER/INDEX/CONSTRAINT 按连接 `search_path` 解析。
- 更完整的设计与限制见 [DESIGN.md](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/DESIGN.md) 和 [README.md](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/README.md)。
