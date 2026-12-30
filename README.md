# sqlmodel-sync

面向 SQLModel / SQLAlchemy 的**只增、无损**数据库表结构同步库。

在应用代码里直接调用 `sync_schema(engine, SQLModel.metadata)`，库会把"模型声明的期望结构"与"数据库实际结构"做对比，**只执行白名单内的增量与可证明无损的修改**；任何会删列、删表、删约束，或可能丢数据/改值的操作都只会被报告，永远不会自动执行。因此它适合放在发布启动流程里，不会因为外键依赖或历史数据导致发布失败。

```python
from sqlmodel import SQLModel, create_engine
from sqlmodel_sync import sync_schema

engine = create_engine("postgresql+psycopg://user:pass@host/app")
result = sync_schema(engine, SQLModel.metadata)
print(result.summary())
```

## 让 AI 直接使用

- [AI_USAGE.md](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/AI_USAGE.md)：**复制即用的中文 / 英文提示词** + API 速查 + 常见代码模板（FastAPI、时间字段、改名、类型修改、CI 检查、异步等）
- [llms.txt](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/llms.txt)：给 AI 工具读取的精简索引与关键约束
- [CHANGELOG.md](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/CHANGELOG.md)：版本更新记录

把 `AI_USAGE.md` 里的提示词整段发给 AI 编程助手，并附上你的 SQLModel 模型代码，它就能按本库的正确用法接入 `sync_schema()` / `async_sync_schema()`，不会误用 `create_all`、Alembic 或擅自删除字段。

## 特性

- **期望状态收敛、幂等**：不需要迁移版本文件；重复调用第二次零操作，中途失败重跑即可收敛。
- **代码直接调用**：`sync_schema()` 同步版 / `async_sync_schema()` 异步版，全部能力通过 Python API 调用，库不提供 CLI。
- **字段修改是一级能力**：默认值、可空性、类型放宽/收窄/跨族转换、注释、改名（显式声明）都支持，且修改前有只读预检。
- **完整对象覆盖**：表、列、主键、唯一约束/唯一索引、普通/复合/表达式/部分索引、外键（含复合、自引用、循环）、CHECK、PG 枚举、注释、生成列；ORM 的 `Relationship` 不产生 DDL，但其依赖的外键、唯一键、多对多中间表全部同步。
- **四级风险模型**：`A` 新增 / `M` 无损修改 / `X` 需显式开启 / `D` 永不自动（只报告）。
- **原厂 DDL 保护**：diff 只构造白名单操作；另有 `guard` 对最终 SQL 做二次断言，任何 `DROP COLUMN / DROP TABLE / TRUNCATE / DELETE` 等都会抛出内部错误。
- **生产友好**：库级互斥锁（PG advisory lock / MySQL `GET_LOCK` / SQLite 文件锁）、DDL 锁超时、执行后校验、审计历史表、并发索引、`NOT VALID` 约束。
- **三种方言**：PostgreSQL、MySQL/MariaDB、SQLite（SQLite 支持事务内重建表以完成字段修改）。
- **中文报错友好**：预检失败给出原因与违规数据样本，不抛异常、不中断其它可执行操作。

## 安装

```bash
pip install sqlmodel-sync
# 或从源码
pip install -e ".[dev]"
```

依赖：`sqlalchemy>=2.0`、`sqlmodel>=0.0.16`。数据库驱动（psycopg/pymysql/aiosqlite 等）由使用方自行安装。

## 驱动复用（不捆绑数据库驱动）

本库**不内置、不安装、不强制任何数据库驱动**，而是复用 SQLModel/SQLAlchemy 应用已有的 `Engine` / `AsyncEngine`（同一个连接池、同一份驱动与连接配置）：

```python
# 同步：复用 SQLModel 应用已有的 Engine
result = sync_schema(app_engine, SQLModel.metadata)

# 异步：复用 SQLModel + SQLAlchemy AsyncEngine 已有的连接池
result = await async_sync_schema(app_async_engine, SQLModel.metadata)
```

- 方言判断只看 `dialect.name`（`postgresql` / `mysql` / `sqlite`），不看驱动名：`mysql+pymysql`、`mysql+aiomysql`、`mysql+asyncmy` 都走同一套 MySQL 逻辑；`postgresql+psycopg`、`postgresql+asyncpg` 都走同一套 PostgreSQL 逻辑。
- 库内部不会 `create_engine` 新驱动；即使 PG `CREATE INDEX CONCURRENTLY` 需要在 autocommit 连接上执行，也复用传入 Engine 的同一个连接池（`sync_engine.connect()`），不新建引擎/驱动配置。
- `tests/` 里的 `psycopg / asyncpg / pymysql / aiomysql / asyncmy / aiosqlite` 只是 `[project.optional-dependencies].live` 测试驱动，不是运行时依赖。
- API 只接收应用已有的 `Engine` / `Connection` / `AsyncEngine`，不接受 DSN 字符串，也不调用 `create_engine()` 新建驱动。

## 快速开始

### 在应用启动时调用

```python
from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI
from sqlmodel import SQLModel, create_engine
from sqlmodel_sync import sync_schema, Policy

engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 多 worker 同时启动是安全的：advisory lock 串行化，后来者重新 diff 后得到空计划
    result = await asyncio.to_thread(
        sync_schema,
        engine,
        SQLModel.metadata,
        policy=Policy(
            modify_columns=True,        # 默认开启
            allow_widen=True,           # 默认开启
            allow_narrow=False,         # 收窄需显式开启（且必须预检通过）
            allow_cast=False,           # 跨类型族转换需显式开启
        ),
    )
    logger.info(result.summary())
    yield

app = FastAPI(lifespan=lifespan)
```

> **为什么用 `asyncio.to_thread`？可以同步调用吗？**
> `sync_schema()` 是同步阻塞函数（内部用同步 SQLAlchemy `Engine`）。在 `async def lifespan` 里**可以直接调用** `result = sync_schema(engine, SQLModel.metadata)`（不要 `await`），但执行期间会阻塞事件循环；启动阶段尚未接流量，耗时短时通常可以接受。`await asyncio.to_thread(sync_schema, ...)` 只是把同步函数放到工作线程，避免长时间/远程数据库 DDL 阻塞事件循环。
> 如果应用本身使用 `AsyncEngine`（SQLAlchemy 异步），更推荐 `await async_sync_schema(async_engine, SQLModel.metadata)`，不需要 `to_thread`。注意 `to_thread` 里请传 `Engine`，不要传跨线程创建的 `Connection` / `Session`。

只同步部分模型（推荐显式传 `models`，避免漏导入模型导致外键/关系缺失）：

```python
from app.models import User, Order, OrderItem

result = sync_schema(engine, models=[User, Order, OrderItem])
```

### 先看计划、再执行

```python
plan_result = sync_schema(engine, SQLModel.metadata, mode="plan")
print(plan_result.explain())     # 人读：操作级别、状态、SQL、预检阻塞原因
print(plan_result.to_sql())      # 全部 SQL（不含分号外的额外逻辑）

if not plan_result.needs_attention:
    print("数据库已与模型一致")
```

`mode="check"` 与 `plan` 一样只读，但适合 CI：存在待执行操作、被阻塞项或结构性差异时 `needs_attention` 为 `True`，CI 脚本只需检查该属性并决定是否返回非零退出码。

### 异步引擎

```python
from sqlmodel_sync import async_sync_schema

result = await async_sync_schema(async_engine, SQLModel.metadata)
```

`sync_schema(engine, ...)` 只接收应用已有的 `Engine` 或 `Connection`；`async_sync_schema(async_engine, ...)` 只接收 `AsyncEngine`。库不会创建新的 Engine/驱动，也不会读取 DSN。

## 字段修改

默认策略下，修改必须能证明无损，否则被 `BLOCKED` 跳过（不执行、不抛异常，其它操作继续）：

| 变化 | 级别 | 预检 / 默认行为 |
|---|---|---|
| 新增可空列 | A | 自动执行 |
| 新增 `NOT NULL` 列 + `server_default` | A | 自动执行；旧行获得默认值 |
| 新增 `NOT NULL` 列，无 `server_default`，表非空 | A（阻塞） | 预检 `COUNT(*)`；非空 → `BLOCKED`，空表可加 |
| 设置/删除 `server_default` | M | 自动执行 |
| `NULL → NOT NULL` | M | 预检 NULL 行数；有 NULL → `BLOCKED` |
| `NOT NULL → NULL` | M | 自动执行（纯放松） |
| 类型放宽：`VARCHAR(50)→VARCHAR(100)`、`INT→BIGINT`、`NUMERIC(10,2)→NUMERIC(12,2)`、`VARCHAR→TEXT` | M | `allow_widen=True` 时自动；超行数阈值需 `allow_expensive` |
| 类型收窄：`VARCHAR(100)→VARCHAR(50)`、`BIGINT→INT`、`TEXT→VARCHAR(n)` | X | 需 `allow_narrow=True`；预检长度/范围/往返转换，有违规 → `BLOCKED` |
| 跨类型族：`TEXT→INTEGER`、`JSON→JSONB`、时区变化 | X | 需 `allow_cast=True`；可用 `Policy(casts={"表.列": "SQL表达式"})` 指定 `USING`；预检 cast + 往返回转 |
| 字段改名 | M | 需在模型显式声明 `renamed_from`；执行 `RENAME COLUMN`，保留数据与依赖 |
| 字段注释、表注释 | M | 自动（SQLite 不支持注释） |
| 主键、identity/自增、生成列表达式变化 | D | 只报告，不自动改 |
| 模型删除列 / 表 / 索引 / 约束 | D | 只报告，永不自动删 |

改名声明：

```python
from sqlalchemy import Column, String

class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    mobile: str = Field(
        sa_column=Column("mobile", String(32), info={"sync": {"renamed_from": "phone"}})
    )
    # 表级改名：Table.info = {"sync": {"renamed_from": "old_table"}}
```

跨类型转换示例：

```python
policy = Policy(
    allow_cast=True,
    casts={"user.age_text": "age_text::integer"},
)
```

未声明的改名不会被猜测：表现为"新增新列 + 旧列保留并报告"（即 expand 模式），旧列需人工清理。

## 时间类字段（created_at / updated_at）

时间字段分两件事处理：**列类型**和**默认值/自动更新语义**。

### 类型

- `datetime` / `DateTime`：PG 是 `TIMESTAMP`（无时区）或 `TIMESTAMP WITH TIME ZONE`（`DateTime(timezone=True)`）；MySQL 是 `DATETIME`（不存时区）；SQLite 是 `DATETIME`（文本存储）。
- `date` / `time` / `Interval` 等类型按方言编译后归一化比较；`DateTime` 不带时区 ↔ 带时区属于类型 `cast`（X 级，需 `allow_cast=True` 且往返预检通过才会执行）。
- SQLite 不保存时区信息，MySQL `DATETIME` 也不保存时区；时区统一建议在应用层转 UTC。

### Python 侧默认值 vs 数据库侧默认值（关键区别）

| 写法 | 是否进入 DDL | 本库行为 |
|---|---|---|
| `Field(default_factory=lambda: datetime.now(timezone.utc))` | ❌ 否（Python 侧默认） | diff 完全忽略；不会创建 `DEFAULT` |
| `Field(sa_column_kwargs={"onupdate": ...})` / `Column(..., onupdate=...)` | ❌ 否（ORM `UPDATE` 时由 SQLAlchemy 填充） | 不产生 `ON UPDATE` DDL；改变它不会触发迁移 |
| `Column(DateTime(timezone=True), server_default=func.now())` | ✅ 是 | 参与 diff/DDL；反射与模型比对；`SET DEFAULT / DROP DEFAULT` 为 M 级自动修改 |
| MySQL `server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")` | ✅ 是 | 作为完整默认表达式比对与生成，反射回来也带 `ON UPDATE ...`，二次同步幂等 |
| `server_default=func.now()` + `onupdate=func.now()` | `server_default` 是 DDL；`onupdate` 只是 Python 侧 | 只创建 `DEFAULT`，不会生成 MySQL `ON UPDATE`；PG 无列级 ON UPDATE，需要触发器或应用层 `onupdate` |

因此，**给已有非空表新增 `created_at NOT NULL` 时，只写 Python `default_factory` 会被预检阻塞**，因为数据库里没有 `DEFAULT`；必须使用 `server_default=func.now()`（或先加可空列/回填，或人工 backfill）。

Python 侧默认（不进 DDL）：

```python
from datetime import datetime, timezone
from sqlmodel import Field, SQLModel

class Item(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column_kwargs={"onupdate": lambda: datetime.now(timezone.utc)},
    )
```

数据库侧默认（推荐用于 `created_at`；`updated_at` 看方言）：

```python
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, func, text
from sqlmodel import Field, SQLModel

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
```

MySQL 如果想要**数据库在 UPDATE 时自动刷新 `updated_at`**，使用 MySQL 列级语法（PG 没有对应列属性，需要触发器）：

```python
class MyItem(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        sa_column=Column(
            DateTime,
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"),
        ),
    )
```

### 默认值归一化

反射回来的默认值写法会和模型不同（例如模型 `func.now()` 在 MySQL 生成 `now()`，反射为 `CURRENT_TIMESTAMP`）。本库在比较前归一化：

- `now()`（MySQL） / `CURRENT_TIMESTAMP()` / `CURRENT_TIMESTAMP` → 视为等价（`now(6)` ↔ `CURRENT_TIMESTAMP(6)`）；
- PostgreSQL `now()` ↔ `CURRENT_TIMESTAMP` 视为等价；
- `CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP` 完整保留比较；
- 此逻辑不影响字符串字面量（例如 `'now()'` 仍是字符串值）。

## 支持对象矩阵

| 对象 | SQLModel / SQLAlchemy 来源 | 新增 | 修改 | 模型移除 |
|---|---|---|---|---|
| 表 | `table=True` 模型 / `Table` | `CREATE TABLE`（按 FK 拓扑序，循环 FK 后置） | 显式 `renamed_from` 表改名 | 只报告 |
| 列 | 字段 / `sa_column` | `ADD COLUMN` | 见上表；MySQL 用完整 `MODIFY COLUMN` | 只报告 |
| 主键 | `Field(primary_key=True)` / `PrimaryKeyConstraint` | 随建表 | 只报告（D） | D |
| 唯一约束 | `Field(unique=True)` / `UniqueConstraint` | 重复预检后 `ADD CONSTRAINT` | 显式命名 + `replace_named_constraints=True` 替换 | 默认报告；`allow_relax_constraints=True` 可删 |
| 唯一索引 | `Field(unique=True, index=True)` / `Index(unique=True)` | 重复预检后 `CREATE UNIQUE INDEX` | 显式命名 + `replace_named_indexes=True` 重建 | 只报告 |
| 普通索引（含复合、表达式、部分、DESC、PG INCLUDE/USING） | `Field(index=True)` / `Index` | 按签名去重后创建 | 同上 | 只报告 |
| 外键（含复合、自引用、循环、ondelete/onupdate） | `Field(foreign_key=...)` / `ForeignKeyConstraint` | 孤儿行预检后添加；PG 默认 `NOT VALID` | 显式命名 + `replace_named_constraints=True` | 默认报告；`allow_relax_constraints=True` 可删 |
| CHECK | `CheckConstraint` | `(expr) IS FALSE` 预检后添加；PG 默认 `NOT VALID` | 显式命名 + `replace_named_constraints=True` | 默认报告；`allow_relax_constraints=True` 可删 |
| 枚举 | `sa.Enum` | PG：`CREATE TYPE` + 新值 `ADD VALUE`；MySQL 内联 | PG 新增值自动；删值/重排只报告 | 报告 |
| 注释 | `Column(comment=...)` / `Table(comment=...)` | 建表时 | PG `COMMENT ON`；MySQL 随完整列定义/表选项 | — |
| 生成列 | `Computed(...)` | 建表时 | 变化只报告（D） | 报告 |

ORM 关系说明：

- `Relationship()` / `relationship()` 本身**不产生任何 DDL**，同步库完全不处理。
- 多对一 = 子表外键；一对多 = 同一外键的反向；一对一 = 外键 + 唯一键；多对多 = 显式 `table=True` 的 `link_model` 中间表（两列外键 + 复合主键），中间表按普通表完整同步。
- `Field(unique=True)` 产生唯一约束；`Field(unique=True, index=True)` 产生唯一索引——两者语义都是唯一，diff 会交叉识别，不会重复创建。

## Policy 默认值速查

```python
from sqlmodel_sync import Policy

policy = Policy(
    create_tables=True, add_columns=True, create_indexes=True, add_constraints=True,
    modify_columns=True, allow_widen=True, allow_narrow=False, allow_cast=False, casts={},
    allow_renames=True, rename_tables=True,
    replace_named_indexes=False, replace_named_constraints=False, allow_relax_constraints=False,
    sqlite_rebuild_tables=False,
    pg_create_index_concurrently=False,
    pg_create_unique_constraint_concurrently=False,
    pg_add_constraint_not_valid=True, pg_validate_new_constraints=False,
    max_rows_for_rewrite=500_000, allow_expensive=False,
    lock_timeout=5.0, db_lock_timeout=5.0, statement_timeout=None,
    on_lock_unavailable="skip", on_blocked="skip",
    record_history=True, history_table="_sqlmodel_sync_log",
    verify_after_apply=False, max_block_sample=3,
)
```

`on_blocked="raise"`：任何预检阻塞时不执行任何操作并抛出 `SyncBlockedError`（默认 `skip` 会跳过阻塞项，继续执行其它安全项）。

## 预检与安全保证

1. **Diff 只产生白名单操作**：代码中不存在生成 `DROP COLUMN / DROP TABLE / TRUNCATE` 的分支。
2. **执行前只读预检**：重复行、NULL、孤儿行、CHECK 违规、长度/范围/往返转换、大表行数估算；违规时 `op.status="blocked"`，附带原因与样本（最多 3 行）。
3. **DDL Guard 兜底**：`guard_plan()` 扫描每条生成 SQL：`DROP TABLE` 仅允许出现在 SQLite 事务重建内部，`DROP COLUMN`、`TRUNCATE`、`DELETE FROM` 永远禁止，`DROP CONSTRAINT/INDEX/DEFAULT` 只允许对应显式操作。
4. **SQLite 重建表**：事务内 `CREATE 新表 → 复制数据 → 校验行数一致 → DROP 旧表 → RENAME → 重建索引/约束`，前后临时关闭 `foreign_keys` 并做 `foreign_key_check`；失败整体回滚。默认关闭，由 `sqlite_rebuild_tables=True` 显式开启。
5. **旧对象保留**：库中多出来的列、表、索引、唯一键、外键、CHECK 只出现在 `result.skipped`（级别 D），不会执行任何删除；即使触发了 SQLite 重建，额外列/索引/约束也会被保留（除非显式 `allow_relax_constraints=True`）。

## 执行模型

- **互斥锁**：PostgreSQL `pg_try_advisory_lock` 轮询（key 由引擎 URL+schema 哈希）；MySQL `GET_LOCK`；SQLite 文件锁（`:memory:` 用进程内锁）。拿不到锁默认跳过本次同步并给出 warning（`on_lock_unavailable="raise"` 可改为抛错）。
- **事务**：PG 把同一批 DDL 放在一个事务内，失败整体回滚；`CREATE INDEX CONCURRENTLY` / unique `CONCURRENTLY` 自动提交后单独 autocommit 连接执行。MySQL DDL 非事务，靠幂等重跑收敛。SQLite 每条语句自动提交，重建表单独事务。
- **幂等**：重复对象错误（duplicate column/table/index 等）归类为 `already_exists`，不算失败。
- **会话超时**：`db_lock_timeout` 设置 PG `lock_timeout` / MySQL `lock_wait_timeout` / SQLite `busy_timeout`；`statement_timeout` 设置 PG `statement_timeout`。
- **审计**：默认写入 `_sqlmodel_sync_log`（plan hash、desired/actual hash、已执行/跳过项、耗时、方言、应用版本）；历史表自动从同步范围排除；写失败只告警不影响发布。
- **校验**：`Policy(verify_after_apply=True)` 执行后重新反射并 diff，剩余操作写入 `result.verification_plan` / `result.warnings`。

## 方言差异与已知限制

### PostgreSQL

- 支持 `SERIAL` / `IDENTITY`、PG ENUM（`CREATE TYPE` / `ADD VALUE`）、列/表注释、`INCLUDE`/`USING`/部分索引、`NOT VALID` + 可选 `VALIDATE CONSTRAINT`。
- `CREATE INDEX CONCURRENTLY`（`pg_create_index_concurrently`）与并发的唯一约束路径（`pg_create_unique_constraint_concurrently`）不能运行在事务块内：必须传 `Engine`（不能只传已有 `Connection`），执行器会复用该 Engine 的连接池，在提交前序事务后用 autocommit 连接执行，并把该操作标记为 `nontransactional`。传已有 `Connection` 时这些操作会抛 `SQLModelSyncError`。
- `ALTER TYPE ... ADD VALUE` 单独在独立事务/连接中提交，保证后续操作可以使用新值。
- 类型比较：`FLOAT` 与 `DOUBLE PRECISION` 视为同一 64 位浮点类型（`REAL`/`FLOAT(24)` 为 32 位）；`TIMESTAMP(6)` 与默认 `TIMESTAMP`（精度 6）等价，其他精度（如 `TIMESTAMP(3)`）会被识别为类型差异；`DOUBLE`/`DOUBLE PRECISION` 在 DDL 中始终输出合法的 `DOUBLE PRECISION`。
- 索引：支持表达式索引（反射的 `lower(name::text)` 会归一化为 `lower(name)`）、`WHERE` 部分索引、`USING` 方法、`INCLUDE` 覆盖列、`DESC` 排序（读取反射 `column_sorting`）；`IndexIR.signature()` 对显式 `ASC` 与默认方向等价处理。
- 已存在表 `ADD COLUMN` 带列注释时，会同时生成 `ALTER TABLE ... ADD COLUMN` 和 `COMMENT ON COLUMN ...` 两条语句。
- 新建表的外键顺序：PostgreSQL 上引用**独立唯一索引**（如 `Field(unique=True, index=True)`）的新表外键、循环外键，以及目标表当前缺少唯一索引的外键都会延迟到 `AddForeignKeyOp`（在 `CreateIndex` / `AddUnique` 之后执行）；引用内联主键/唯一约束的外键仍内联。
- 非默认 schema：建表语句带 `table.schema`，反射使用 `schema=`；但 `ALTER/INDEX/CONSTRAINT` 语句默认按连接 `search_path` 解析表名，多 schema 场景建议将目标 schema 放入 `search_path` 或按 schema 分库运行。

### MySQL / MariaDB

- 修改列使用**完整列定义**的 `MODIFY COLUMN`；未获准的变更（例如被 policy 跳过的收窄类型）不会被带入语句，避免静默改写。同列多个允许的属性变化合并成一条 `MODIFY`。
- 不支持部分索引 / `INCLUDE`（diff 会跳过并给出原因）；ENUM 内联在列类型中；不支持 `NOT VALID`、`VALIDATE`（相应选项对 MySQL 无效）。
- DDL 隐式提交、无法回滚整份计划；依赖重复执行 + 幂等分类收敛。MySQL 8 的 `ALGORITHM=INSTANT/INPLACE` 在线 DDL 提示/参数未自动注入（gh-ost/pt-osc 也不在库内实现），大表修改可用 `allow_expensive=False` + 行数阈值先在 `plan` 阶段拦住。
- MySQL 会为外键列自动创建索引；反射层通过列/名称启发式识别为隐式索引，仅作为 notice，不当作 drift，也不会删除。
- 反射会把唯一约束同时报告为唯一索引；反射层已通过 `duplicates_constraint` / 名称映射去重。
- MySQL 反射的字符类型会带 `COLLATE utf8mb4_...` 后缀；本库在类型比较时忽略 collation/字符集后缀，**不管理列级/表级 collation 变更**（显式 collation 不会触发 ALTER）。对带自定义 collation 的已有列执行 `MODIFY COLUMN` 时，本库不会回写 collation（可能回到表默认值），这类表建议人工核对。
- 类型比较：MySQL 裸 `FLOAT` 按 32 位单精度、`DOUBLE`/`REAL` 按 64 位处理（`FLOAT(24)` 32 位、`FLOAT(53)` 64 位）；`INTEGER UNSIGNED` 等无符号类型按整数位宽分类，有符号↔无符号视为 `cast`；`YEAR`、`BIT` 单独成族。
- 默认值归一化（按列类型）：`BOOLEAN` 的 `true`/`false` 与 `'1'`/`'0'` 等价；`INTEGER`/`DECIMAL`/`FLOAT` 的 `'0'`/`'0.00'` 等按数值与小数位归一化；`YEAR` 的 `'2024'`→`2024`；`BIT` 的 `b'0'`/`0` 按数值归一化；`VARCHAR` 默认 `'123'` 保留引号，不会被当成数字。
- MySQL 反射会丢失 `BIT` 列的默认值（SQLAlchemy 返回 None），本库会回查 `information_schema.COLUMNS.COLUMN_DEFAULT` 作为兜底。
- 新建表的外键顺序：MySQL 对新建表的所有外键统一不内联，改由 `AddForeignKeyOp` 在所有 `CREATE TABLE`、`CREATE INDEX`、唯一约束之后创建。这样 `Field(unique=True, index=True)` 产生的独立唯一索引会先建好，再建外键，避免 MySQL 6125；同样覆盖自引用唯一索引与“父表已存在但缺索引”的半迁移重试。
- 表达式默认值（如 `uuid()`、`(1 + 2)`、`json_object()`）在 MySQL DDL 中自动加括号（`DEFAULT (uuid())`），以满足 MySQL 8.0.13+ 的表达式默认值语法。
- `SET('a','b')` 类型编译时只大写类型关键字、保留字面量大小写；反射的 `column_sorting` 缺失时按约定忽略索引 `ASC/DESC` 方向差异（仅按列/表达式定义匹配）。
- CHECK 约束反射会把每个比较项包一层括号（如 `((`age` is null) or (`age` >= 0))`），字符串字面量前还会带 `_utf8mb4` 字符集前缀（如 `_utf8mb4'admin'`）；表达式规范化会去掉标识符引号、简单谓词括号、字符集前缀及逗号/括号空白，确保与模型声明幂等匹配。
- PostgreSQL 会把 `identity_code IN ('admin','manager','expert')` 反射成 `identity_code::text = ANY (ARRAY['admin'::character varying, ...]::text[])`；`canonical_expr` 也会将其归一化回 `identity_code in ('admin','manager','expert')`，避免 unnamed CHECK 在下次同步时重复尝试添加（重名冲突）。

### SQLite

- 原生支持：新表、加列（常量默认值）、建索引、删/改显式命名索引、改列名、改表名。
- 原生不支持 `ALTER COLUMN` 与 `ALTER TABLE ADD CONSTRAINT`：默认只报告（级别 X / D）；设置 `Policy(sqlite_rebuild_tables=True)` 后在事务内重建表完成类型/可空/默认值/约束修改，失败整体回滚。
- SQLite 不支持列/表注释、`INCLUDE`、索引访问方法；表达式索引在 SQLAlchemy 反射中会被跳过，库通过 `sqlite_master` 将此类索引标记为 opaque 并按名称匹配，避免重复创建；opaque 索引仅按名称识别，无法可靠比较定义变化。
- 排序方向（ASC/DESC）在 SQLite/MySQL 反射中不可靠，索引签名比较忽略方向；新建索引仍按模型编译准确 SQL。
- `sqlite_rebuild_tables` 默认 `False`；它面向开发/测试库，生产建议 PostgreSQL/MySQL。

### 通用限制（不做的事）

- 不处理触发器、视图、存储过程、RLS 策略、GRANT/角色、分区、独立序列、表空间/存储引擎选项。
- 不自动删除任何列/表/索引（除非 `allow_relax_constraints=True` 显式放松约束；索引仍只报告）。
- 不自动修改主键、identity/自增策略、生成列表达式（只报告 D）。
- 不猜测改名：表/列改名必须 `info={"sync": {"renamed_from": "old"}}` 声明。
- 不执行数据回填（DML）；新增 `NOT NULL` 列需要 `server_default` 或先在低峰/人工回填后再同步。
- 传入已有 `Connection` 时，库会管理事务边界（可能 commit/rollback），生产建议传 `Engine`。
- 多 schema 的 `ALTER` 语句限定见上。
- `normalise_default` / 类型比较是尽力而为的方言归一化；无法可靠比较时宁可报告也不自动改。
- 生成列/复杂 CHECK 的表达式比较基于规范化文本（去引号、去部分括号、去 PG cast）；PostgreSQL 反射生成列时可能把 `first || ' ' || last` 展开为 `(((first)::text || ' '::text) || (last)::text)`，可能仍被报告为“生成列定义变化”（D 级、只报告、永不自动改），不影响数据与表结构。
- 修改被外键/复杂 CHECK 引用的列类型时，PostgreSQL / MySQL 可能要求先删除并重建依赖约束；本库不会自动拆装外键约束，这类变更会由数据库报错或需要人工迁移脚本。

## 手动测试：真实创建数据表

可以直接运行示例脚本 [examples/manual_create_tables.py](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/examples/manual_create_tables.py)。它用 SQLModel 定义了一组演示模型（表、唯一索引、普通索引、CHECK、外键、多对多中间表），通过 `sync_schema()` 真实建表，并在第二次调用时验证幂等；**表会保留下来供手工检查**，脚本最后打印清理 SQL。

```powershell
# PostgreSQL：在指定数据库里创建独立的 sqlmodel_sync_manual_* schema
$env:SQLMODEL_SYNC_DEMO_DSN = "postgresql+psycopg://user:pass@host:5432/postgres"
.venv\Scripts\python.exe examples\manual_create_tables.py

# MySQL：创建独立的 sqlmodel_sync_manual_* 数据库
$env:SQLMODEL_SYNC_DEMO_DSN = "mysql+pymysql://root:pass@host:3306/"
.venv\Scripts\python.exe examples\manual_create_tables.py

# 不设置环境变量时：使用本地 SQLite 文件 manual_sync_demo.db
.venv\Scripts\python.exe examples\manual_create_tables.py
```

脚本会创建 4 张演示表：`demo_team`、`demo_hero`、`demo_tag`、`demo_hero_tag_link`，以及审计表 `_sqlmodel_sync_log`；结束后按输出的 `DROP SCHEMA ... CASCADE` / `DROP DATABASE ...` 清理即可。

> 注意：PowerShell 建议用**单引号**给 `SQLMODEL_SYNC_DEMO_DSN` 赋值；密码中的 `@` 必须 URL 编码为 `%40`（例如 `P%40ssword`），不要把示例里的 `<密码>` 原样运行，否则会报 `password authentication failed`。

### 全字段类型与属性模型（MySQL / PostgreSQL）

[examples/full_types_models.py](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/examples/full_types_models.py) 定义了一套覆盖所有通用字段类型与常见属性的 SQLModel 模型（5 张表：`alltypes_parent`、`alltypes_child`、`alltypes_profile`、`alltypes_tag`、`alltypes_child_tag_link`），包括：

- 整数族 `Integer / SmallInteger / BigInteger`、`Numeric(12,2) / Decimal`、`Float`、`Boolean`
- `String`、`Text`、`CHAR(8)`、`JSON`、`LargeBinary`、`Uuid`、`Enum`、`Date`、`Time`、`DateTime(timezone=True)`
- 主键、复合主键、自增、可空/非空、`default` / `default_factory`、`server_default=func.now()` / `text(...)`、`onupdate=func.now()`、列/表注释
- `unique=True`（唯一约束）、`unique=True, index=True`（唯一索引）、`index=True`、复合唯一约束、复合索引、CHECK（含 `IN (...)`）
- `Field(foreign_key=..., ondelete=...)` 与 `ForeignKeyConstraint` 两种外键写法（CASCADE / SET NULL）、一对一、一对多、多对多 `link_model`

手动运行（只支持 PostgreSQL / MySQL；表保留供检查，结束打印清理 SQL）：

```powershell
# PostgreSQL：隔离 schema
$env:SQLMODEL_SYNC_TYPES_DSN = 'postgresql+psycopg://user:pass@host:5432/postgres'
.venv\Scripts\python.exe examples\full_types_manual_test.py

# MySQL：隔离 database
$env:SQLMODEL_SYNC_TYPES_DSN = 'mysql+pymysql://root:pass@host:3306/'
.venv\Scripts\python.exe examples\full_types_manual_test.py
```

脚本会执行两次 `sync_schema()` 验证幂等、打印反射后的列类型/默认值/索引/唯一约束/外键/CHECK、插入样例行验证数据库默认值并验证 CHECK 能拒绝非法数据；第二步不是空计划或最终 `plan` 仍有差异时返回非零退出码。

### 修改已有表字段属性（v1 → v2）

[examples/full_types_models_v2.py](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/examples/full_types_models_v2.py) 是同一组表的“下一版本”模型，[examples/full_types_alter_test.py](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/examples/full_types_alter_test.py) 会对刚才由 `full_types_manual_test.py` 创建的真实表执行属性修改，并逐项验证修改结果、幂等性和已有数据保留。**必须先运行一次 `full_types_manual_test.py`**。

```powershell
# 沿用创建脚本的 DSN
$env:SQLMODEL_SYNC_TYPES_DSN = 'postgresql+psycopg://user:pass@host:5432/postgres'
# 如果只存在一个 sqlmodel_sync_types_* schema 会自动选择；否则设置：
$env:SQLMODEL_SYNC_TARGET_SCHEMA = 'sqlmodel_sync_types_...'
.venv\Scripts\python.exe examples\full_types_alter_test.py

# MySQL 同理（自动选择或设置 TARGET_DATABASE / --database）
$env:SQLMODEL_SYNC_TYPES_DSN = 'mysql+pymysql://root:pass@host:3306/'
$env:SQLMODEL_SYNC_TARGET_DATABASE = 'sqlmodel_sync_types_...'
.venv\Scripts\python.exe examples\full_types_alter_test.py
```

v2 相比 v1 的改动（全部是默认 Policy 下可自动执行的 A/M 级操作）：

- **长度放宽**：`alltypes_parent.name` 64→128、`alltypes_child.name` 100→200、`nullable_text` 200→300、`char_code` CHAR(8)→CHAR(12)、`server_default_text` 32→64、`unique_text` 40→60、`unique_index_text` 40→80、`alltypes_tag.label` 32→64
- **数值精度放宽**：`amount`、`price` `NUMERIC(12,2)→NUMERIC(14,2)`
- **默认值变更**：`status` `'draft'→'active'`、`server_default_text` `'default-value'→'new-default'`、`enum_val` `'draft'→'active'`（CHECK / ENUM 仍合法）
- **可空性放松**：`bool_flag` `NOT NULL→NULL`
- **注释新增/修改**：`alltypes_child` 的 name/nullable_text/notes/char_code/small_int/big_int/float_val/bool_flag/price/status/server_default_text/unique_text/unique_index_text/json_data/binary_data/uuid_val/enum_val/date_val/time_val/created_at/updated_at，以及父表/标签/Profile 的多列注释；`alltypes_parent`、`alltypes_child` 表注释
- **新增可空列**：`alltypes_child.remarks VARCHAR(120)`（带注释）
- 未改动：主键、外键、唯一性、索引定义、CHECK、枚举值和关系

脚本会用默认 `Policy()` 执行 `sync_schema(..., models=ALL_TYPES_MODELS_V2)`，预期 PostgreSQL 和 MySQL 都是 `applied=31, blocked=0, skipped=0`（MySQL 另有 2 条外键自动索引 notice）；然后验证：

- 第二次同步零操作（幂等）
- 反射到的长度/精度/可空/默认值/注释/新增列全部符合 v2（逐项输出 OK/FAIL）
- 已有行数不变、样例行原值不变（改默认值不会改已有数据）
- 插入一条只给 `(parent_id, name)` 的新行：`status=active`、`server_default_text=new-default`、`enum_val=active`
- 最后 `mode="plan"` 无剩余差异；表和数据保留供检查，并打印清理 SQL

> `full_types_models.py` 与 `full_types_models_v2.py` 使用相同表名，必须分别在独立进程运行（不要把两个模块 import 到同一个进程）；如果存在多个 `sqlmodel_sync_types_*` 目标，自动识别会报错并列出候选，按提示设置 `SQLMODEL_SYNC_TARGET_SCHEMA` / `SQLMODEL_SYNC_TARGET_DATABASE` 或传 `--schema` / `--database` 即可。

如果只想跑 pytest 里现成的真实数据库用例（注意：用例结束会自动删除临时 schema/数据库）：

```powershell
$env:SQLMODEL_SYNC_TEST_PG_DSN = "postgresql+psycopg://user:pass@host:5432/postgres"
$env:SQLMODEL_SYNC_TEST_MYSQL_DSN = "mysql+pymysql://root:pass@host:3306/"
.venv\Scripts\python.exe -m pytest tests/test_live_dialects.py -k "create_idempotent_and_enforce_constraints" -v -s
```

## 测试

```bash
# 本地测试（不连外部数据库）：72 passed, 52 skipped（live 用例自动跳过）
python -m pytest

# 真实 PostgreSQL + MySQL 集成测试
$env:SQLMODEL_SYNC_TEST_PG_DSN = "postgresql+psycopg://user:pass@host:5432/postgres"
$env:SQLMODEL_SYNC_TEST_MYSQL_DSN = "mysql+pymysql://user:pass@host:3306/"
python -m pytest
```

当前测试覆盖：

- 单元/本地（60 个）：类型归一化/比较规则（SQLite/PG/MySQL，含 MySQL collation 后缀忽略）、默认值归一化、表达式/谓词括号规范化、diff 级别与策略、重命名、约束/索引替换、枚举、拓扑/循环外键、DDL guard、指纹稳定性。
- DDL 渲染：PostgreSQL 与 MySQL 的建表、ALTER、索引、约束、NOT VALID/VALIDATE、CONCURRENTLY、并发唯一约束、完整 MODIFY、表注释、约束放松。
- 端到端（真实 SQLite）：SQLModel 关系/多对多中间表/唯一索引/CHECK、首次建库与幂等、create_all 兼容、加列阻塞与回填、可空/默认值重建、收窄/跨族转换预检、数值精度预检、唯一/FK/CHECK 重建、表/列改名（含与重建组合）、额外对象永不删除、循环/自引用外键、表达式/部分索引幂等、行数阈值、约束放松、verification/history、文件锁。
- 异步（`async_sync_schema`）：SQLite + aiosqlite（建表、幂等、事务重建、阻塞）、PostgreSQL + psycopg async / asyncpg（建表、字段修改、阻塞、幂等、`CONCURRENTLY` 并发索引与并发唯一约束、`verify_after_apply`）、MySQL + aiomysql / asyncmy（建表、字段修改、阻塞、幂等、AUTOCOMMIT 下审计历史持久化）。
- 真实数据库参数化（`tests/test_live_dialects.py`，52 个用例；同时运行两种方言时 47 passed / 5 按方言跳过）：每个用例在 PostgreSQL 临时 schema 或 MySQL 临时 database 中运行并清理，覆盖建表/关系/约束执行、新增带注释列、新建表外键引用独立唯一索引的 fresh / half-migrated 场景（PG/MySQL）、幂等、PG/MySQL 方言专属类型（JSONB/ARRAY/INET/…、YEAR/BIT/SET/ENUM/…）、布尔/数值/浮点/时间/YEAR/BIT/表达式默认值、表达式/部分/DESC/INCLUDE/USING 索引、unnamed CHECK `IN (...)` 反射归一化（MySQL `_utf8mb4` / PG `= ANY(ARRAY)`）、时间字段默认值（`func.now()` / `CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP`）、加列与 NOT NULL 阻塞/回填、放宽/收紧/收窄/跨族转换与预检、唯一/FK/CHECK 新增与替换、索引/约束替换、表/列改名、额外对象保留、PG 枚举与 NOT VALID/VALIDATE、PG 并发索引与并发唯一约束、MySQL 完整 `MODIFY`/注释/ENUM 幂等、advisory lock/`GET_LOCK` 跳过。

## 开发

```bash
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -e ".[dev,live]"
# live 额外依赖：psycopg[binary]、asyncpg、pymysql、aiomysql、asyncmy、cryptography
# 运行时依赖仍只有 sqlalchemy + sqlmodel；驱动由使用方按自己的 AsyncEngine 选择
.venv/Scripts/python.exe -m pytest
```

模块结构与设计细节见 [DESIGN.md](https://github.com/LatreviousYI/sqlmodel_sync/blob/main/DESIGN.md)。
