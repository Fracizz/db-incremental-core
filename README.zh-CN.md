# db-incremental-core

[English](README.md) | **简体中文**

在执行 MySQL / MariaDB 增量备份前确定要读取的 binlog 区间，在恢复前校验备份链并排出恢复顺序。从 NEMPanel 提取，支持 Python 3.11+，运行时仅依赖标准库。

[下载 wheel](https://github.com/Fracizz/db-incremental-core/releases/latest) · [备份示例](#增量规划示例) · [恢复示例](#恢复链示例) · [API](#对外接口)

## 安装

从本仓库的 [Releases](https://github.com/Fracizz/db-incremental-core/releases) 下载 wheel 后安装：

```bash
python -m pip install --no-index ./db_incremental_core-0.1.4-py3-none-any.whl
```

也可以克隆源码后安装。构建依赖使用阿里云源：

```bash
git clone https://github.com/Fracizz/db-incremental-core.git
cd db-incremental-core
python -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ .
```

当前通过 GitHub 发布源码与制品，未发布到 PyPI。

## 增量规划示例

```python
from db_incremental_core import (
    BinlogPosition,
    build_binlog_read_args,
    plan_incremental_backup,
)

plan = plan_incremental_backup(
    BinlogPosition("mysql-bin.000001", 100),
    BinlogPosition("mysql-bin.000001", 200),
    available_files=["mysql-bin.000001"],
    allow_rotation=False,
)
assert plan.files == ("mysql-bin.000001",)

args = build_binlog_read_args("mysql", plan)
assert args == [
    "--read-from-remote-server",
    "--skip-gtids",
    "--start-position=100",
    "--stop-position=200",
    "mysql-bin.000001",
]
```

`available_files` 必须由调用方提供，并按服务端 binlog 顺序排列；规划器以这份清单为依据，不自行查询或证明服务端日志完整性。

## MySQL 按库读取示例

只按默认库过滤可能漏掉显式指定库名的建表语句。下面用一页模拟事件展示如何保留 `shop` 的建表语句、跳过另一个库的删表语句，再按原顺序读取行事件。

```python
from db_incremental_core import BinlogPosition, plan_database_reads, plan_incremental_backup

name = "mysql-bin.000001"
plan = plan_incremental_backup(
    BinlogPosition(name, 100), BinlogPosition(name, 220),
    available_files=[name], allow_rotation=False,
)
events = [
    (name, 100, "Query", 1, 150, "CREATE TABLE shop.items (id INT)"),
    (name, 150, "Query", 1, 180, "DROP TABLE other.old_items"),
    (name, 180, "Table_map", 1, 200, ""),
    (name, 200, "Write_rows", 1, 220, ""),
]
reads = plan_database_reads(plan, {}, lambda file, pos: events, database="shop")
assert [(r.plan.start.position, r.plan.end.position, r.table_ddl) for r in reads] == [
    (100, 150, True), (180, 220, False),
]
```

实际接入时，`read_page(file, pos)` 从指定位置开始，按顺序返回一页未经筛选的 `SHOW BINLOG EVENTS` 六列记录。跨文件时，第二个参数 `sizes` 需提供末文件之前各文件的字节数。

- 按顺序处理每个区间，使用 `build_binlog_read_args("mysql", read.plan)` 生成基础参数。调用方须为行事件添加 `--database=shop`，只有 `table_ddl=True` 的区间才省略该参数。
- 仅支持能确认归属的独立单表 DDL，包括部分 `CREATE TABLE`、`ALTER TABLE` 和 `DROP TABLE`。遇到无法判定的语句、未知事件或区间缺口时会抛出 `IncrementalChainBrokenError`。此时应停止或重建全量基线。所有区间都读取成功后才能发布归档。
- 如果区间内只有其他库的 DDL，返回的空区间起止坐标都等于原终点。记录空增量并推进坐标即可。MariaDB 建议使用 `database=None` 校验纯行事务，遇到 DDL 时停止。

## 恢复链示例

```python
from db_incremental_core import BackupPoint, BinlogPosition, plan_restore

baseline = BinlogPosition("mysql-bin.000001", 100)
full = BackupPoint(
    id=1, kind="full", database="business", parent_id=None,
    start=None, end=baseline, status="success", archive="full.sql.gz",
    chain_id="example-chain",
)
incremental = BackupPoint(
    id=2, kind="incremental", database="business", parent_id=1,
    start=baseline, end=BinlogPosition("mysql-bin.000001", 200),
    status="success", archive="incremental.sql.gz", chain_id="example-chain",
)
restore = plan_restore([full, incremental], selected_id=2, target_database="business")
assert [point.id for point in restore] == [1, 2]
```

`archive` 仅表示调用方保存的归档标识，规划器不检查归档实物。执行恢复前，调用方必须检查每份归档的存在性和完整性。

增量 ROW 事件内嵌源库名，因此增量链只允许还原到同名数据库；调用方应选择其他实例上的同名空库，避免误写源库。仅全量恢复允许指定其他库名。

## 能力与边界

- 从导出快照文本解析 binlog 坐标，避免使用事后查询的位置充当全量基线。
- 固定增量区间 `[start, end)`，检查日志是否存在、坐标是否倒退及是否允许轮转。
- 按增量次数、链龄和坐标状态决定执行增量或自动转全量。
- 校验恢复链的全量根节点、父子关系、链 ID、源库、成功状态和连续坐标。
- 为 MySQL / MariaDB 生成各自的 binlog 读取参数，不包含连接信息或凭据。

本库返回规划数据和参数，不连接数据库、不执行 mysqlbinlog、不读取归档、不还原 SQL。数据库连接、归档完整性检查、命令执行、权限、审计和任务记录由调用方负责。

## 对外接口

| 接口 | 用途 |
| --- | --- |
| `BinlogPosition` | 不可变的 binlog 文件名和非负位置 |
| `IncrementalPlan` | 起点、终点与所需日志文件清单 |
| `BackupPoint` | 恢复节点：类型、父节点、坐标、状态、归档与链 ID |
| `IncrementalChainBrokenError` | 无法证明增量链连续时抛出的 `ValueError` 子类 |
| `parse_snapshot_position(output)` | 解析快照里的 SOURCE / MASTER 坐标；缺失返回 `None` |
| `decide_backup_mode(...)` | 返回是否执行增量及中文原因；禁止自动转全量时可抛出断链异常 |
| `plan_incremental_backup(...)` | 检查区间和日志清单，返回增量计划 |
| `BinlogRead` | 读取区间及标记单表 DDL 的 `table_ddl` 字段 |
| `plan_database_reads(plan, sizes, read_page, *, database)` | 按事件顺序返回指定库的读取区间 |
| `verify_row_events(plan, sizes, read_page)` | 校验纯行事务区间，拒绝 DDL 和不连续事件 |
| `binlog_reader_flags(db_type)` | 返回厂商对应的远程读取参数 |
| `build_binlog_read_args(db_type, plan)` | 返回不包含凭据的读取参数列表 |
| `plan_restore(...)` | 校验恢复链，返回按恢复顺序排列的节点元组 |
| `positions_contiguous(configs, ...)` | 兼容旧字典记录的坐标连续性检查 |
| `validate_restore_target(...)` | 拒绝增量恢复时改名目标库 |

### 跨文件增量与升级注意事项

`decide_backup_mode` 默认将轮转视为断链。支持轮转的调用方可在决策、区间规划和恢复时显式传入 `allow_rotation=True`。决策通过后仍须调用 `plan_incremental_backup` 核对服务端当前日志清单，并将完整的 `plan.files` 保存到 `BackupPoint.files`。

从 0.1.1 升级时请检查旧字典记录。即使允许轮转，跨文件节点缺少 `binlog_files` 清单或清单首尾与起止文件不符时，`positions_contiguous` 也会返回 `False`。

## 开发与验证

在本仓库根目录执行：

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows PowerShell 使用 .venv\Scripts\Activate.ps1
python -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ -e '.[dev]'
python -m pytest -q
```

测试不连接数据库或外部服务，覆盖区间校验、厂商参数、自动转全量策略、50 节点恢复链、中间断链及同库多链隔离。单元测试结果不代表真实数据库备份或恢复验收。

使用 uv 构建 wheel 和源码包（`pyproject.toml` 已配置阿里云依赖源）：

```bash
uv build --wheel --sdist
```

报告问题时请提供 Python 版本和可复现的脱敏样例，不提交密码、Token、连接串或真实业务数据。

## 许可证

[MIT](LICENSE) © 2026 Fracizz
