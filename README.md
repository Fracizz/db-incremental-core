# db-incremental-core

**English** | [简体中文](README.zh-CN.md)

Plan which MySQL or MariaDB binlogs to capture, then validate and order the backup chain before restoring it. Extracted from NEMPanel for Python 3.11+, with zero runtime dependencies.

[Download the wheel](https://github.com/Fracizz/db-incremental-core/releases/latest) · [Backup example](#incremental-backup-example) · [Restore example](#restore-chain-example) · [API](#public-api)

## Installation

Download the wheel from [Releases](https://github.com/Fracizz/db-incremental-core/releases), then install it:

```bash
python -m pip install --no-index ./db_incremental_core-0.1.4-py3-none-any.whl
```

Alternatively, clone the repository and install from source. Build dependencies use the Aliyun PyPI mirror:

```bash
git clone https://github.com/Fracizz/db-incremental-core.git
cd db-incremental-core
python -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ .
```

Source code and packages are currently distributed through GitHub. The package is not published on PyPI.

## Incremental backup example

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

The caller must supply `available_files` in server binlog order. The planner relies on this list; it does not query the server or independently verify the completeness of its logs.

## Reading one MySQL database

Filtering by the default database alone can miss a fully qualified `CREATE TABLE`. This simulated page keeps the table definition for `shop`, skips a drop in another database, and preserves the order of the remaining events.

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

In production, `read_page(file, pos)` must return one ordered, unfiltered page of six-column `SHOW BINLOG EVENTS` rows starting at the requested position. For intervals spanning multiple files, pass the byte size of each file except the last in the `sizes` mapping.

- Process each range in order. Start with `build_binlog_read_args("mysql", read.plan)` and add `--database=shop` for row events. Omit that filter only for ranges marked `table_ddl=True`.
- The planner accepts a subset of standalone, single-table `CREATE TABLE`, `ALTER TABLE`, and `DROP TABLE` statements with an identifiable database. Ambiguous statements, unknown events, and gaps raise `IncrementalChainBrokenError`. Stop or start a new full backup in that case. Publish the archive only after all reads succeed.
- If the interval contains only DDL for other databases, the planner returns an empty range at the original end position. Record an empty increment and advance the checkpoint. For row-only validation on MariaDB, pass `database=None` to reject DDL.

## Restore chain example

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

`archive` is an archive identifier supplied by the caller. The planner does not inspect archive contents. Before executing a restore, the caller must verify that every archive exists and passes integrity checks.

Incremental ROW events contain the source database name, so incremental chains can only be restored to a database with the same name. Use an empty database on another instance to avoid writing to the source database. Full-only restores may use a different database name.

## Features and scope

- Parse binlog coordinates from dump snapshots instead of using a later server position as the full-backup baseline.
- Plan a fixed incremental interval `[start, end)` and check log availability, coordinate order, and rotation policy.
- Decide whether to use an incremental or full backup based on chain depth, age, and coordinate availability.
- Validate restore chains: full-backup root, parent relationships, chain IDs, source database, successful status, and continuous coordinates.
- Generate vendor-specific binlog reader arguments for MySQL and MariaDB without connection details or credentials.

The library returns plans and arguments. The calling application handles database connections, archive integrity checks, command execution, authorization, auditing, and task records. The planner does not execute mysqlbinlog or restore SQL.

## Public API

| API | Purpose |
| --- | --- |
| `BinlogPosition` | Immutable binlog filename and nonnegative position |
| `IncrementalPlan` | Start and end coordinates with the required log files |
| `BackupPoint` | Restore node: kind, parent, coordinates, status, archive, and chain ID |
| `IncrementalChainBrokenError` | A `ValueError` subclass raised when incremental continuity cannot be established |
| `parse_snapshot_position(output)` | Parse SOURCE / MASTER coordinates from a snapshot; return `None` when absent |
| `decide_backup_mode(...)` | Return an incremental/full decision and a Chinese explanation; raise a chain error when automatic full fallback is disabled |
| `plan_incremental_backup(...)` | Validate the interval and log list, then return an incremental plan |
| `BinlogRead` | A read plan and a `table_ddl` flag for single-table DDL |
| `plan_database_reads(plan, sizes, read_page, *, database)` | Return ordered read ranges for a database |
| `verify_row_events(plan, sizes, read_page)` | Validate a row-only interval and reject DDL or gaps |
| `binlog_reader_flags(db_type)` | Return vendor-specific remote binlog reader flags |
| `build_binlog_read_args(db_type, plan)` | Return reader arguments without credentials |
| `plan_restore(...)` | Validate a restore chain and return its nodes in restore order |
| `positions_contiguous(configs, ...)` | Check coordinate continuity for legacy dictionary records |
| `validate_restore_target(...)` | Reject database renaming for incremental restores |

### Rotation and upgrade notes

`decide_backup_mode` treats log rotation as a broken chain by default. To opt in, pass `allow_rotation=True` during mode selection, interval planning, and restore. After mode selection, call `plan_incremental_backup` with the current server log list and store the complete `plan.files` in `BackupPoint.files`.

When upgrading from 0.1.1, check legacy dictionary records. Even with rotation enabled, `positions_contiguous` now returns `False` for a cross-file interval if `binlog_files` is missing or its first and last filenames do not match the interval endpoints.

## Development and validation

Run these commands from the repository root:

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# On Windows PowerShell, use .venv\Scripts\Activate.ps1
python -m pip install --index-url https://mirrors.aliyun.com/pypi/simple/ -e '.[dev]'
python -m pytest -q
```

Tests run without database connections or external services. They cover interval validation, vendor-specific arguments, full-backup fallback, a 50-node restore chain, gaps within a chain, and isolation between chains for the same database. Passing unit tests does not establish that backups or restores work against a live database.

Build the wheel and source distribution with uv. The Aliyun dependency index is configured in `pyproject.toml`:

```bash
uv build --wheel --sdist
```

When reporting an issue, include your Python version and a reproducible, sanitized example. Do not submit passwords, tokens, connection strings, or real business data.

## License

[MIT](LICENSE) © 2026 Fracizz
